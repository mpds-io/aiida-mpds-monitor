import json
import logging
import re
import shutil
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Iterable, List, Optional

from aiida import load_profile as load_aiida_profile
from aiida.orm import CalcJobNode, load_node, WorkChainNode

try:
    from dft_organizer.core import archive_and_save
except ModuleNotFoundError as exc:
    if exc.name != "dft_organizer.core":
        raise
    from dft_organizer.archive import archive_and_save

from .status import excluded_from_archive

logger = logging.getLogger(__name__)

INPUT_GENERATION_PROCESS_LABELS = frozenset({"FleurinputgenCalculation"})

LABEL_DICT = {
    "Elastic constants": "ELASTIC",
    "Phonon frequencies": "PHONON",
    "Geometry optimization": "STRUCT",
    # "":"TRANSPORT",
    # "":"ELECTRON",
}

# Phonon summary parameters, shared with the dft_organizer phonon reporting.
PHONON_MESH = [8, 8, 8]


def _requires_saved_input(calculation: Any) -> bool:
    """CRYSTAL-style calculations must carry their submitted INPUT deck.

    FLEUR runs keep their inputs among the retrieved files (``inp.xml``) and
    the phonopy post-processing stores its parameters as node data, so for
    those a missing repository INPUT never aborts the archive.
    """
    process_label = getattr(calculation, "process_label", "") or ""
    if isinstance(process_label, str) and process_label.startswith("Fleur"):
        return False
    if process_label == "PhonopyCalculation":
        return False
    return True


def _node_marker(node: Any):
    """Return a stable traversal marker for an AiiDA node or test double."""
    node_uuid = getattr(node, "uuid", None)
    if node_uuid:
        return "uuid", str(node_uuid)

    node_pk = getattr(node, "pk", None)
    if node_pk is not None:
        return "pk", node_pk

    return "object", id(node)


def _node_description(node: Any) -> str:
    """Return a concise description of an AiiDA process node."""
    process_label = getattr(node, "process_label", None) or type(node).__name__
    identifier = getattr(node, "pk", None) or getattr(node, "uuid", None) or "unknown"
    process_state = getattr(node, "process_state", None)
    state = getattr(process_state, "value", process_state)
    exit_status = getattr(node, "exit_status", None)
    return f"{process_label} {identifier} (state={state or 'unknown'}, exit_status={exit_status})"


def unsuccessful_subnodes(nodes: Iterable[Any]) -> List[Any]:
    """Collect strict readiness blockers, preserving inspection errors for the caller."""
    pending = list(nodes)
    visited = set()
    unsuccessful = []

    while pending:
        node = pending.pop()
        marker = _node_marker(node)
        if marker in visited:
            continue
        visited.add(marker)
        if excluded_from_archive(node):
            continue

        if getattr(node, "is_finished_ok", False) is not True:
            unsuccessful.append(node)
        pending.extend(list(node.called))
    return unsuccessful


def validate_subnodes_succeeded(nodes: Iterable[Any]) -> bool:
    """Return True only when the supplied processes and all descendants succeeded."""
    try:
        unsuccessful = [_node_description(node) for node in unsuccessful_subnodes(nodes)]
    except Exception as exc:
        print(f"Archive generation skipped: could not inspect subnodes: {exc}")
        return False

    if unsuccessful:
        print(
            "Archive generation skipped because not all subnodes finished "
            f"successfully: {', '.join(unsuccessful)}"
        )
        return False

    return True


def validate_archive_contents(archive_root: Path) -> bool:
    """Return ``True`` when at least one non-empty calculation folder exists."""
    archive_root = Path(archive_root)
    calculation_dirs = sorted(path for path in archive_root.iterdir() if path.is_dir())
    if not calculation_dirs:
        return False

    return all(
        any(path.is_file() for path in calculation_dir.rglob("*"))
        for calculation_dir in calculation_dirs
    )


def _finalize_archive(source_dir: Path, dest_path: Path) -> Optional[Path]:
    """Confirm that archive_and_save created the expected archive and move it if needed.

    archive_and_save always writes ``{resolved_source_dir}.7z`` next to the source
    directory. If *dest_path* differs from that location, the file is moved.
    Returns the path to the final archive, or ``None`` if nothing was created.
    """
    resolved = Path(source_dir).resolve()
    expected = resolved.parent / f"{resolved.name}.7z"
    if not expected.exists():
        return None

    dest = Path(dest_path)
    if dest.resolve() != expected:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(expected), str(dest))

    return dest


def _safe_dir_name(name: str) -> str:
    """Create a filesystem-safe directory name from a node label."""
    result = str(name).strip().replace("/", "_").replace("\\", "_")
    if result in ("", ".", ".."):
        raise ValueError("Calculation directory name must not be empty or a traversal component")
    return result


def _copy_retrieved(
    folder: Any, destination: Path, *, exclude: frozenset[str] = frozenset()
) -> List[str]:
    """Copy the repository tree, skipping explicitly excluded relative paths."""
    repository = getattr(getattr(folder, "base", None), "repository", folder)
    names = [name for name in folder.list_object_names() if name not in exclude]
    if hasattr(repository, "walk"):
        for directory, directories, files in repository.walk():
            target = destination / directory
            target.mkdir(parents=True, exist_ok=True)
            for name in files:
                relative = str(Path(directory) / name)
                if relative in exclude:
                    continue
                with repository.open(relative, "rb") as source, (target / name).open("wb") as dest:
                    shutil.copyfileobj(source, dest)
    else:
        for name in names:
            with folder.open(name, "rb") as source, (destination / name).open("wb") as dest:
                shutil.copyfileobj(source, dest)
    return names


def _copy_calculation_input(
    calculation: Any, destination: Path, retrieved_names: Iterable[str], required: bool = True
) -> bool:
    """Add the submitted input from the CalcJob repository as ``INPUT``.

    Input files are stored on the CalcJob itself and need not be retrieved from
    the remote computer. Prefer an INPUT already copied from retrieved data.
    The input deck is mandatory for CRYSTAL calculations: an archive without
    the submitted d12 has lost the important input data. Other engines (FLEUR,
    phonopy) ship their inputs among the retrieved files (``inp.xml``,
    ``INPUT.json``), so for them the copy is best-effort: a missing repository
    input never aborts the archive, and FLEUR's ``inp.xml`` keeps its own name.
    """
    if "INPUT" in retrieved_names and (destination / "INPUT").is_file():
        return True

    try:
        repository = calculation.base.repository
        input_filename = calculation.get_option("input_filename") or "INPUT"
        candidates = list(dict.fromkeys([input_filename, "INPUT"]))
        if not required:
            candidates.append("inp.xml")
        for filename in candidates:
            try:
                with repository.open(filename, "rb") as source:
                    contents = source.read()
            except FileNotFoundError:
                continue
            # CRYSTAL decks are normalized to INPUT; other engines keep the
            # original name (FLEUR's inp.xml is what consumers look for).
            target = "INPUT" if required else filename
            (destination / target).write_bytes(contents)
            return True
        if required:
            logger.warning(
                "Archive generation skipped: no saved INPUT for %s",
                _node_description(calculation),
            )
        else:
            logger.info(
                "No repository input for %s: relying on the retrieved files",
                _node_description(calculation),
            )
    except Exception as exc:
        if required:
            logger.warning(
                "Archive generation skipped: could not copy INPUT for %s: %s",
                _node_description(calculation),
                exc,
            )
        else:
            logger.info("Could not copy input for %s: %s", _node_description(calculation), exc)
    return not required


def _iter_called_descendants(nodes: Iterable[Any], *, strict: bool = False) -> Iterable[Any]:
    """Yield all process nodes called below *nodes* in depth-first order."""
    roots = list(nodes)
    visited = {_node_marker(node) for node in roots}
    pending = []

    for node in reversed(roots):
        try:
            pending.extend(reversed(list(node.called)))
        except Exception as exc:
            if strict:
                raise
            print(f"Warning: Could not inspect subnodes of {_node_description(node)}: {exc}")

    while pending:
        node = pending.pop()
        marker = _node_marker(node)
        if marker in visited:
            continue
        visited.add(marker)
        yield node

        try:
            pending.extend(reversed(list(node.called)))
        except Exception as exc:
            if strict:
                raise
            print(f"Warning: Could not inspect subnodes of {_node_description(node)}: {exc}")


def _cleanup_staging(directory: Path, root: Path) -> None:
    """Remove this job's staging files and the shared root only when empty."""
    try:
        if directory.exists():
            shutil.rmtree(directory)
    except OSError as exc:
        logger.warning("Could not clean up temporary directory %s: %s", directory, exc)
    try:
        root.rmdir()
    except OSError:
        pass  # Another job or persistent coordination files may still use the root.


def _iter_archive_calculations(
    parent_node: Any, base_nodes: Iterable[Any], *, strict: bool = False,
) -> Iterable[Any]:
    """Include the parent's own CalcJobs as well as those below its workflows."""
    direct = [node for node in parent_node.called if isinstance(node, CalcJobNode)]
    visited = set()
    for node in chain(direct, _iter_called_descendants(base_nodes, strict=strict)):
        if not isinstance(node, CalcJobNode):
            continue
        marker = _node_marker(node)
        if marker not in visited:
            visited.add(marker)
            yield node


def _write_phonon_outputs(phonopy_instance: Any, force_constants: Any, directory: Path) -> None:
    """Run the phonon post-processing and write the standard Phonopy outputs."""
    ph = phonopy_instance
    ph.force_constants = force_constants
    ph.symmetrize_force_constants()
    ph.run_mesh(PHONON_MESH)
    ph.run_qpoints([[0.0, 0.0, 0.0]])
    ph.run_thermal_properties(t_min=0, t_max=300, t_step=300)

    with TemporaryDirectory(dir=directory.parent) as temporary:
        staging = Path(temporary)
        ph.qpoints.write_yaml(filename=str(staging / "qpoints.yaml"))
        ph.mesh.write_hdf5(filename=str(staging / "mesh.hdf5"))
        ph.thermal_properties.write_yaml(filename=str(staging / "thermal_properties.yaml"))
        published = []
        try:
            for path in staging.iterdir():
                target = directory / path.name
                path.replace(target)
                published.append(target)
        except OSError:
            for target in published:
                target.unlink(missing_ok=True)
            raise


def _write_calculation_phonon_outputs(calculation: Any, directory: Path) -> None:
    """Export phonons when the calculation provides the required AiiDA data."""
    if getattr(calculation, "process_label", None) != "PhonopyCalculation":
        return
    try:
        phonopy_data = calculation.inputs.phonopy_data
        force_constants_node = calculation.outputs.output_force_constants
    except AttributeError:
        return
    try:
        _write_phonon_outputs(
            phonopy_data.get_phonopy_instance(),
            force_constants_node.get_array("force_constants"),
            directory,
        )
    except Exception as exc:
        logger.warning("Could not write Phonopy outputs for calculation %s: %s", calculation.pk, exc)


def has_publishable_results(
    parent_node: Any, base_nodes: Iterable[Any], *, strict: bool = False,
) -> bool:
    """Require successful retrieved results beyond input generation.

    Retrieved-file inspection errors propagate so callers can retry instead of
    treating an unavailable repository as an empty result.
    """
    found = False
    for calculation in _iter_archive_calculations(parent_node, base_nodes, strict=strict):
        if excluded_from_archive(calculation):
            continue
        if getattr(calculation, "is_finished_ok", False) is not True:
            continue
        if calculation.process_label in INPUT_GENERATION_PROCESS_LABELS:
            continue
        retrieved = getattr(calculation.outputs, "retrieved", None)
        if retrieved is not None and retrieved.list_object_names():
            if not strict:
                return True
            # A preview must not declare a partial, unreadable archive ready to upload.
            found = True
    return found


def generate_archive(
    uuid: str,
    archive_path: Optional[Path] = None,
    tmp_root: Optional[Path] = None,
    save_input_json: bool = False,
) -> Optional[Path]:
    """
    Generate a 7z archive for the AiiDA calculation with given UUID.

    Creates a temporary folder with the calculation's retrieved files, its saved INPUT and
    an ``INPUT.json`` (if requested and parameters exist), then compresses it using
    :func:`dft_organizer.core.archive_and_save`.
    """
    try:
        calc = load_node(uuid)
    except Exception as e:
        print(f"Failed to load node {uuid}: {e}")
        return None

    if excluded_from_archive(calc) or not validate_subnodes_succeeded([calc]):
        return None

    repo_folder = getattr(calc.outputs, "retrieved", None)
    if repo_folder is None:
        print(f"No retrieved folder for calculation {uuid}")
        return None

    if tmp_root is None:
        tmp_root = Path.cwd() / "aiida_archives_tmp"
    tmp_root = Path(tmp_root)
    tmp_root.mkdir(parents=True, exist_ok=True)

    calc_dir = tmp_root / uuid
    if calc_dir.exists():
        shutil.rmtree(calc_dir)
    calc_dir.mkdir(parents=True, exist_ok=True)

    result = None
    try:
        # Copy all files from retrieved folder
        try:
            names = _copy_retrieved(repo_folder, calc_dir)
        except Exception as e:
            print(f"Error copying files for {uuid}: {e}")
            return None

        if not _copy_calculation_input(calc, calc_dir, names, required=_requires_saved_input(calc)):
            return None

        # Write INPUT.json if parameters are present
        try:
            params = None
            if save_input_json and hasattr(calc.inputs, "parameters"):
                try:
                    params = calc.inputs.parameters.get_dict()
                except Exception:
                    params = None

            if params:
                with (calc_dir / "INPUT.json").open("w") as f:
                    json.dump(params, f, indent=2, default=str)
        except Exception:
            pass

        if archive_path is None:
            archive_path = tmp_root.parent / f"{uuid}.7z"
        archive_path = Path(archive_path)

        # archive_and_save creates {calc_dir}.7z next to calc_dir
        _ = archive_and_save(calc_dir, make_report=False)

        result = _finalize_archive(calc_dir, archive_path)
        if result:
            print(f"Archive created: {result}")
        else:
            print(f"Failed to create archive for {uuid}")
        return result

    finally:
        # The compressor writes beside calc_dir; discard incomplete output on failure.
        intermediate = calc_dir.with_name(f"{calc_dir.name}.7z")
        if result is None or Path(result).resolve() != intermediate.resolve():
            try:
                intermediate.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not delete temporary archive %s: %s", intermediate, exc)
        _cleanup_staging(calc_dir, tmp_root)


def generate_parent_archive(
    parent_uuid: str,
    base_nodes: Optional[List[WorkChainNode]] = None,
    archive_path: Optional[Path] = None,
    tmp_root: Optional[Path] = None,
    require_all_subnodes: bool = True,
    save_input_json: bool = False,
    stage_nodes: Optional[Dict[str, Any]] = None,
    strict_inspection: bool = False,
) -> Optional[Path]:
    """
    Generate a 7z archive for the parent WorkChain with subdirectories for each
    descendant CalcJob.

    Uses a temporary directory under ``tmp_root/{parent_uuid}`` and removes it
    after compression.
    """
    try:
        parent = load_node(parent_uuid)
    except Exception as e:
        print(f"Failed to load parent node {parent_uuid}: {e}")
        return None

    try:
        parent_subnodes = list(parent.called)
    except Exception as exc:
        print(f"Could not inspect child nodes of parent {parent_uuid}: {exc}")
        return None

    if base_nodes is None:
        base_nodes = parent_subnodes

    if not base_nodes and not any(isinstance(node, CalcJobNode) for node in parent_subnodes):
        print(f"No child nodes found for parent {parent_uuid}")
        return None

    nodes_to_validate = base_nodes
    if require_all_subnodes and not validate_subnodes_succeeded(nodes_to_validate):
        return None

    if tmp_root is None:
        tmp_root = Path.cwd() / "aiida_archives_tmp"
    tmp_root = Path(tmp_root)
    tmp_root.mkdir(parents=True, exist_ok=True)

    parent_tmp = tmp_root / parent_uuid
    parent_label = getattr(parent, "label", None) or parent_uuid
    parent_dir_name = _safe_dir_name(parent_label)
    archive_root = parent_tmp / parent_dir_name

    # Remove any existing temp dir for this parent, then create fresh
    if parent_tmp.exists():
        shutil.rmtree(parent_tmp)
    archive_root.mkdir(parents=True, exist_ok=True)

    try:
        # Traverse every nested workflow and collect retrieved data from CalcJobs.
        skipped = []
        for calculation in sorted(
            _iter_archive_calculations(parent, base_nodes, strict=strict_inspection),
            key=lambda node: getattr(node, "pk", None) or 0,
        ):
            if not isinstance(calculation, CalcJobNode):
                continue

            if excluded_from_archive(calculation):
                logger.info("Excluding flagged CRYSTAL calculation %s", calculation.pk)
                continue

            process_label = getattr(calculation, "process_label", "")
            is_crystal_calculation = (
                isinstance(process_label, str)
                and process_label.startswith("Crystal")
                and process_label.endswith("Calculation")
            )
            if getattr(calculation, "is_finished_ok", False) is not True:
                skipped.append(calculation.pk)
                logger.warning(
                    "Leaving unsuccessful calculation out of archive %s: %s",
                    parent_dir_name,
                    _node_description(calculation),
                )
                continue

            label = getattr(calculation, "label", None)
            if not label or not str(label).strip():
                label = process_label or f"calculation_{calculation.pk}"

            label_ = _safe_dir_name(label)
            match = re.search(r"\s(\w+\s\w+)\s(?=\[\d+\])", label_)
            calculation_type = match.group(1) if match else label_
            label_str = LABEL_DICT.get(calculation_type, calculation_type)

            try:
                repo_folder = getattr(calculation.outputs, "retrieved", None)
                if repo_folder is None:
                    continue
                names = repo_folder.list_object_names()
            except Exception as e:
                print(
                    f"Warning: Could not access retrieved folder for {label_} {calculation.pk}: {e}"
                )
                return None

            if not names:
                continue

            calculation_dir = archive_root / label_str
            if is_crystal_calculation and calculation_dir.exists():
                # A retry must not inherit missing/corrupted files from an older attempt.
                shutil.rmtree(calculation_dir)
            elif calculation_dir.exists():
                suffixed_label = f"{label_str}_{calculation.pk}"
                label_str = suffixed_label
                suffix = 2
                while (archive_root / label_str).exists():
                    label_str = f"{suffixed_label}_{suffix}"
                    suffix += 1
                calculation_dir = archive_root / label_str
            calculation_dir.mkdir(parents=True, exist_ok=False)
            if stage_nodes is not None:
                stage_nodes[label_str] = calculation
            is_phonopy = process_label == "PhonopyCalculation"
            try:
                excluded_files = (
                    frozenset({"_scheduler-stdout.txt", "_scheduler-stderr.txt", "aiida.in", "aiida.out"})
                    if is_phonopy
                    else frozenset()
                )
                _copy_retrieved(repo_folder, calculation_dir, exclude=excluded_files)
            except Exception as exc:
                logger.warning("Could not copy retrieved results for %s: %s", calculation.pk, exc)
                return None

            if not is_phonopy and not _copy_calculation_input(
                calculation, calculation_dir, names, required=_requires_saved_input(calculation)
            ):
                return None

            try:
                params = None
                if not is_phonopy and save_input_json and hasattr(calculation.inputs, "parameters"):
                    try:
                        params = calculation.inputs.parameters.get_dict()
                    except Exception:
                        params = None

                if params:
                    with (calculation_dir / "INPUT.json").open("w") as f:
                        json.dump(params, f, indent=2, default=str)
            except Exception as e:
                print(f"Warning: Could not save INPUT.json for {label_} {calculation.pk}: {e}")

            _write_calculation_phonon_outputs(calculation, calculation_dir)
            if is_phonopy and not any(calculation_dir.iterdir()):
                calculation_dir.rmdir()
                if stage_nodes is not None:
                    stage_nodes.pop(label_str, None)

        if skipped:
            logger.warning(
                "Archive %s left out %d unsuccessful calculation(s): %s",
                parent_dir_name,
                len(skipped),
                ", ".join(map(str, skipped)),
            )

        if archive_path is None:
            # Equal material labels in different parents must not share a local archive.
            archive_path = (
                tmp_root.parent / "archives" / _safe_dir_name(parent_uuid) / f"{parent_dir_name}.7z"
            )
        archive_path = Path(archive_path)

        if not validate_archive_contents(archive_root):
            return None

        # archive_and_save creates {archive_root}.7z next to archive_root
        _ = archive_and_save(archive_root, aiida=True, skip_errors=True)

        result = _finalize_archive(archive_root, archive_path)
        if result:
            print(f"Parent archive created: {result}")
        else:
            print("Failed to create parent archive")
        return result

    finally:
        _cleanup_staging(parent_tmp, tmp_root)


if __name__ == "__main__":
    load_aiida_profile()
    generate_parent_archive("64af6cab-5380-4f66-a37f-e8179455a5f9")
