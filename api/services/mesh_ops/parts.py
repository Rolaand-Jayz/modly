"""Part tools for jointed figures: clay, solids, cuts, toy joints, part swaps.

A "parts file" is a GLB scene with one node per rigid part. Each part node has
its origin on its pivot (the joint it hangs from), and the scene's extras carry
the joint list under ``modly_parts``:

    {"version": 1,
     "parts":  {"<name>": {"parent": "<name>|null", "pivot": [x,y,z], "axis": [x,y,z]}},
     "joints": [{"name", "type", "parent", "child", "pivot", "axis", ...}]}

so a game engine (or Blender) can rebuild the hierarchy without guessing.

Booleans use manifold3d (Apache-2.0), which needs closed, manifold input.
``to_solid`` gets there in three steps, cheapest first: weld the vertices and
try as-is; repair with pymeshlab (close holes, drop non-manifold edges); and
last a voxel remesh, which always closes the surface but softens detail finer
than one voxel. The method used is reported so nothing is silently degraded.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import numpy as np

from .types import MeshOpContext, MeshOpExecutionError, MeshOpResult, MeshOpUnavailableError


META_KEY = "modly_parts"
CLAY_DEFAULT = "#B8B4AC"


# --------------------------------------------------------------------------- loading and saving

def _trimesh():
    try:
        import trimesh
    except ImportError as exc:  # pragma: no cover - trimesh is a hard API requirement
        raise MeshOpUnavailableError("trimesh is not installed") from exc
    return trimesh


def _manifold3d():
    try:
        import manifold3d
    except ImportError as exc:
        raise MeshOpUnavailableError(
            "manifold3d is not installed: pip install manifold3d (needed for cuts and joints)"
        ) from exc
    return manifold3d


def load_parts(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ({part name: mesh in world space}, parts metadata) for a GLB/OBJ/etc.

    Every scene node that carries geometry becomes a part named after the node.
    """
    trimesh = _trimesh()
    loaded = trimesh.load(str(path))
    meta: dict[str, Any] = {}
    parts: dict[str, Any] = {}
    if isinstance(loaded, trimesh.Scene):
        raw = loaded.metadata.get(META_KEY) if isinstance(loaded.metadata, dict) else None
        if isinstance(raw, dict):
            meta = json.loads(json.dumps(raw))
        for node in loaded.graph.nodes_geometry:
            matrix, geom_name = loaded.graph[node]
            geom = loaded.geometry.get(geom_name)
            if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
                continue
            mesh = geom.copy()
            mesh.apply_transform(matrix)
            parts[_unique(str(node), parts)] = mesh
    elif isinstance(loaded, trimesh.Trimesh):
        parts[path.stem] = loaded
    else:
        raise MeshOpExecutionError(f"{path.name} holds no triangle mesh")
    if not parts:
        raise MeshOpExecutionError(f"{path.name} holds no triangle mesh")
    meta.setdefault("version", 1)
    meta.setdefault("parts", {})
    meta.setdefault("joints", [])
    return parts, meta


def save_parts(parts: Mapping[str, Any], meta: Mapping[str, Any], output: Path) -> Path:
    """Write parts as one GLB scene, each node's origin on its recorded pivot."""
    trimesh = _trimesh()
    scene = trimesh.Scene()
    info = meta.get("parts", {})
    for name, mesh in parts.items():
        pivot = np.asarray((info.get(name) or {}).get("pivot") or [0.0, 0.0, 0.0], dtype=float)
        local = mesh.copy()
        local.apply_translation(-pivot)
        scene.add_geometry(
            local, node_name=name, geom_name=name,
            transform=trimesh.transformations.translation_matrix(pivot),
        )
    scene.metadata[META_KEY] = _jsonable(dict(meta))
    output.parent.mkdir(parents=True, exist_ok=True)
    scene.export(str(output))
    return output


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o)))


def _unique(name: str, taken: Iterable[str]) -> str:
    taken = set(taken)
    if name not in taken:
        return name
    index = 2
    while f"{name}_{index}" in taken:
        index += 1
    return f"{name}_{index}"


def _vec(value: Any, what: str, length: int = 3) -> np.ndarray:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{what} must be a list of {length} numbers") from exc
    try:
        array = np.asarray(value, dtype=float).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be a list of {length} numbers") from exc
    if array.size != length or not np.all(np.isfinite(array)):
        raise ValueError(f"{what} must be a list of {length} finite numbers")
    return array


def _unit(value: Any, what: str) -> np.ndarray:
    vector = _vec(value, what)
    norm = float(np.linalg.norm(vector))
    if norm < 1e-12:
        raise ValueError(f"{what} must not be zero")
    return vector / norm


def _parse_list(value: Any, what: str) -> list:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return []
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{what} must be JSON: {exc}") from exc
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError(f"{what} must be a list")
    return value


def _workspace_file(context: MeshOpContext, raw: Any, what: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{what} is required: a workspace file path")
    workspace = context.workspace_dir.resolve()
    candidate = Path(raw)
    resolved = (candidate if candidate.is_absolute() else workspace / candidate).resolve()
    if resolved != workspace and workspace not in resolved.parents:
        raise ValueError(f"{what} must be inside the workspace")
    if not resolved.is_file():
        raise ValueError(f"{what} not found: {raw}")
    return resolved


def _output(context: MeshOpContext, input_path: Path, suffix: str) -> Path:
    if context.output_path is not None:
        return context.output_path
    return context.temp_dir / f"{input_path.stem}_{suffix}.glb"


def _summary(parts: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for name, mesh in parts.items():
        bounds = mesh.bounds
        rows.append({
            "name": name,
            "faces": int(len(mesh.faces)),
            "watertight": bool(mesh.is_watertight),
            "bounds": np.round(bounds, 5).tolist(),
            "center": np.round(bounds.mean(axis=0), 5).tolist(),
            "size": np.round(bounds[1] - bounds[0], 5).tolist(),
        })
    return rows


# --------------------------------------------------------------------------- solids

def _to_manifold(mesh) -> Any:
    m3 = _manifold3d()
    trimesh = _trimesh()
    welded = trimesh.Trimesh(np.asarray(mesh.vertices), np.asarray(mesh.faces), process=True)
    welded.merge_vertices(merge_tex=True, merge_norm=True)
    manifold = m3.Manifold(m3.Mesh(
        vert_properties=np.ascontiguousarray(welded.vertices, dtype=np.float32),
        tri_verts=np.ascontiguousarray(welded.faces, dtype=np.uint32),
    ))
    return manifold


def _manifold_ok(manifold) -> bool:
    return manifold.status().name == "NoError" and not manifold.is_empty() and manifold.volume() > 0


def _from_manifold(manifold):
    trimesh = _trimesh()
    out = manifold.to_mesh()
    vertices = np.asarray(out.vert_properties)[:, :3].astype(float)
    return trimesh.Trimesh(vertices, np.asarray(out.tri_verts, dtype=np.int64), process=False)


def _pymeshlab_repair(mesh):
    try:
        import pymeshlab
    except ImportError:
        return None
    trimesh = _trimesh()
    ms = pymeshlab.MeshSet()
    ms.add_mesh(pymeshlab.Mesh(np.asarray(mesh.vertices, dtype=np.float64), np.asarray(mesh.faces, dtype=np.int32)))
    for step, kwargs in (
        ("meshing_remove_duplicate_vertices", {}),
        ("meshing_remove_duplicate_faces", {}),
        ("meshing_remove_null_faces", {}),
        ("meshing_repair_non_manifold_edges", {}),
        ("meshing_repair_non_manifold_vertices", {}),
        ("meshing_close_holes", {"maxholesize": 100000}),
        ("meshing_re_orient_faces_coherently", {}),
    ):
        try:
            getattr(ms, step)(**kwargs)
        except Exception:  # noqa: BLE001 - each filter is best effort; the result is re-checked
            continue
    current = ms.current_mesh()
    return trimesh.Trimesh(current.vertex_matrix(), current.face_matrix(), process=True)


def _voxel_remesh(mesh, resolution: int):
    """Closed surface from a filled voxel grid (marching cubes). Always manifold."""
    trimesh = _trimesh()
    try:
        from scipy import ndimage
        from skimage import measure
    except ImportError as exc:
        raise MeshOpUnavailableError("voxel remesh needs scipy and scikit-image") from exc
    extent = float(np.max(mesh.extents))
    pitch = extent / float(resolution)
    grid = mesh.voxelized(pitch=pitch)
    filled = ndimage.binary_fill_holes(np.pad(grid.matrix, 2))
    smooth = ndimage.gaussian_filter(filled.astype(np.float32), sigma=0.6)
    verts, faces, _normals, _values = measure.marching_cubes(smooth, level=0.5)
    verts = (verts - 2.0) * pitch
    out = trimesh.Trimesh(verts, faces[:, ::-1], process=True)
    out.apply_transform(grid.transform)
    out.fix_normals()
    return out


def to_solid(mesh, voxel_resolution: int = 384, allow_voxel: bool = True) -> tuple[Any, str]:
    """(manifold3d.Manifold, method) for any triangle mesh; raises if impossible."""
    manifold = _to_manifold(mesh)
    if _manifold_ok(manifold):
        return manifold, "as-is"
    repaired = _pymeshlab_repair(mesh)
    if repaired is not None and len(repaired.faces):
        manifold = _to_manifold(repaired)
        if _manifold_ok(manifold):
            return manifold, "repaired"
    if not allow_voxel:
        raise MeshOpExecutionError(
            "the mesh is not closed and repair could not close it; allow the voxel remesh "
            "(voxel_fallback=true) or fix the mesh first"
        )
    manifold = _to_manifold(_voxel_remesh(mesh, voxel_resolution))
    if _manifold_ok(manifold):
        return manifold, f"voxel remesh ({voxel_resolution})"
    raise MeshOpExecutionError("could not turn the mesh into a closed solid, even by voxel remesh")


# --------------------------------------------------------------------------- op: to_clay

def _hex_rgba(value: str) -> list[float]:
    text = str(value or CLAY_DEFAULT).strip().lstrip("#")
    if len(text) not in (6, 8) or any(c not in "0123456789abcdefABCDEF" for c in text):
        raise ValueError("color must be a hex colour like #B8B4AC")
    channels = [int(text[i:i + 2], 16) / 255.0 for i in range(0, len(text), 2)]
    return channels + [1.0] if len(channels) == 3 else channels


def to_clay(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Drop every texture, vertex colour and material; keep geometry, parts and pivots."""
    trimesh = _trimesh()
    rgba = _hex_rgba(params.get("color", CLAY_DEFAULT))
    roughness = float(params.get("roughness", 0.85))
    loaded = trimesh.load(str(input_path))
    material = trimesh.visual.material.PBRMaterial(
        name="clay", baseColorFactor=rgba, metallicFactor=0.0, roughnessFactor=roughness,
    )
    stripped = 0
    geometries = list(loaded.geometry.values()) if isinstance(loaded, trimesh.Scene) else [loaded]
    for geom in geometries:
        if not isinstance(geom, trimesh.Trimesh):
            continue
        if geom.visual.kind is not None:
            stripped += 1
        geom.visual = trimesh.visual.TextureVisuals(material=material)
    output = _output(context, input_path, "clay")
    loaded.export(str(output))
    context.progress(100, "Clay")
    return MeshOpResult(output, {"parts": len(geometries), "textures_removed": stripped})


# --------------------------------------------------------------------------- op: list_parts

def list_parts(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    parts, meta = load_parts(input_path)
    return MeshOpResult(None, {
        "parts": _summary(parts),
        "pivots": meta.get("parts", {}),
        "joints": meta.get("joints", []),
        "units_hint": "glTF units; Y is up",
    })


# --------------------------------------------------------------------------- op: make_solid

def make_solid(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Close every part into a watertight solid (needed before cuts and joints)."""
    parts, meta = load_parts(input_path)
    resolution = int(params.get("voxel_resolution", 384))
    allow_voxel = bool(params.get("voxel_fallback", True))
    methods = {}
    solids = {}
    for index, (name, mesh) in enumerate(parts.items()):
        context.progress(int(100 * index / max(1, len(parts))), f"Closing {name}")
        manifold, method = to_solid(mesh, resolution, allow_voxel)
        solids[name] = _from_manifold(manifold)
        methods[name] = method
    output = save_parts(solids, meta, _output(context, input_path, "solid"))
    return MeshOpResult(output, {"methods": methods, "parts": _summary(solids)})


# --------------------------------------------------------------------------- op: split_parts

def split_parts(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """One node per connected piece (mode=components) and/or one GLB per part."""
    parts, meta = load_parts(input_path)
    mode = str(params.get("mode", "components"))
    min_faces = int(params.get("min_faces", 200))
    result: dict[str, Any] = {}
    if mode == "components":
        for name, mesh in parts.items():
            groups = _trimesh().graph.connected_components(
                mesh.face_adjacency, nodes=np.arange(len(mesh.faces)), engine="scipy")
            pieces = [mesh.submesh([g], append=True) for g in groups if len(g) >= min_faces]
            pieces.sort(key=lambda p: -len(p.faces))
            if len(pieces) <= 1:
                result[name] = mesh
                continue
            for index, piece in enumerate(pieces):
                result[_unique(f"{name}_{index}", result)] = piece
    else:
        result = dict(parts)
    output = save_parts(result, meta, _output(context, input_path, "parts"))
    files = []
    if bool(params.get("export_each", True)):
        folder = output.with_name(output.stem + "_files")
        folder.mkdir(parents=True, exist_ok=True)
        for name, mesh in result.items():
            target = folder / f"{_safe(name)}.glb"
            mesh.export(str(target))
            files.append(_rel(target, context))
    return MeshOpResult(output, {"parts": _summary(result), "files": files})


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name) or "part"


def _rel(path: Path, context: MeshOpContext) -> str:
    try:
        return path.resolve().relative_to(context.workspace_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------- op: cut_parts

def _align_z(direction: np.ndarray) -> np.ndarray:
    """4x4 rotation taking +Z onto direction."""
    z = np.array([0.0, 0.0, 1.0])
    d = direction / np.linalg.norm(direction)
    v = np.cross(z, d)
    c = float(np.dot(z, d))
    if np.linalg.norm(v) < 1e-9:
        rot = np.eye(3) if c > 0 else np.diag([1.0, -1.0, -1.0])
    else:
        vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
        rot = np.eye(3) + vx + vx @ vx * (1.0 / (1.0 + c))
    matrix = np.eye(4)
    matrix[:3, :3] = rot
    return matrix


def _place(manifold, origin: np.ndarray, direction: np.ndarray):
    """Move a +Z-built primitive so its local origin sits at `origin`, +Z along `direction`."""
    matrix = _align_z(direction)
    matrix[:3, 3] = origin
    return manifold.transform(matrix[:3, :])


def _cylinder(radius: float, start: float, end: float, segments: int = 64):
    m3 = _manifold3d()
    height = max(end - start, 1e-6)
    return m3.Manifold.cylinder(height, radius, radius, segments).translate([0.0, 0.0, start])


def _sphere(radius: float, segments: int = 64):
    m3 = _manifold3d()
    return m3.Manifold.sphere(radius, segments)


def _touching_plane(piece, point: np.ndarray, normal: np.ndarray, radius: float, tol: float) -> bool:
    mesh = piece.to_mesh()
    vertices = np.asarray(mesh.vert_properties)[:, :3]
    offset = vertices - point
    along = offset @ normal
    across = np.linalg.norm(offset - np.outer(along, normal), axis=1)
    return bool(np.any((np.abs(along) <= tol) & (across <= radius + tol)))


def _settle_islands(rest, child):
    """Give each floating island of `rest` (all but its largest piece) to the
    nearer of rest's main body and `child`. Returns (rest, child, moved)."""
    pieces = rest.decompose()
    if len(pieces) <= 1:
        return rest, child, 0
    from scipy.spatial import cKDTree

    pieces.sort(key=lambda piece: -piece.volume())
    main = pieces[0]
    main_tree = cKDTree(np.asarray(main.to_mesh().vert_properties)[:, :3])
    child_tree = cKDTree(np.asarray(child.to_mesh().vert_properties)[:, :3])
    moved = 0
    for piece in pieces[1:]:
        points = np.asarray(piece.to_mesh().vert_properties)[:, :3]
        to_main = float(np.min(main_tree.query(points)[0]))
        to_child = float(np.min(child_tree.query(points)[0]))
        if to_child < to_main:
            child = child + piece
            moved += 1
        else:
            main = main + piece
    return main, child, moved


def cut_parts(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Cut closed, capped parts off a figure at joint planes.

    Each cut takes the region of part `from` on the `normal` side of the plane
    through `point`, limited to a cylinder of `radius` around the axis and
    `length` along it, and optionally by extra half-spaces in `limits`
    ([{point, normal}], keep the normal side: e.g. "only above the hips" for a
    hanging arm), and makes it a new part named `name` whose pivot is `point`. Pieces of that region that do not touch the cut disc (another
    limb passing through the cylinder) stay with `from`.
    """
    cuts = _parse_list(params.get("cuts"), "cuts")
    if not cuts:
        raise ValueError(
            "cuts is required: a list like [{\"name\": \"head\", \"from\": \"body\", "
            "\"point\": [0, 1.6, 0], \"normal\": [0, 1, 0], \"radius\": 0.2}]"
        )
    parts, meta = load_parts(input_path)
    resolution = int(params.get("voxel_resolution", 384))
    allow_voxel = bool(params.get("voxel_fallback", True))
    figure_size = float(max(np.max(m.bounds[1] - m.bounds[0]) for m in parts.values()))
    solids: dict[str, Any] = {}
    methods: dict[str, str] = {}

    def solid(name: str):
        if name not in solids:
            if name not in parts:
                raise ValueError(f"no part named {name!r}; parts are {sorted(parts)}")
            solids[name], methods[name] = to_solid(parts[name], resolution, allow_voxel)
        return solids[name]

    done = []
    warnings: list[str] = []
    for index, cut in enumerate(cuts):
        if not isinstance(cut, dict):
            raise ValueError("each cut must be an object")
        name = str(cut.get("name") or f"part_{index + 1}")
        if name in parts or name in solids:
            raise ValueError(f"part name {name!r} is already used")
        point = _vec(cut.get("point"), f"cuts[{index}].point")
        normal = _unit(cut.get("normal"), f"cuts[{index}].normal")
        source = cut.get("from")
        if source is None:
            source = max(parts, key=lambda key: float(parts[key].volume) if parts[key].is_volume else len(parts[key].faces))
        source = str(source)
        radius = float(cut.get("radius") or figure_size * 4)
        length = float(cut.get("length") or figure_size * 4)
        context.progress(int(90 * index / len(cuts)), f"Cutting {name}")

        body = solid(source)
        # The cut itself is the plane (plus any limit planes): no side wall, so a
        # boot toe or a sleeve reaching past `radius` stays on the new part.
        # `radius` and `length` only choose which pieces past the plane belong
        # to it: those whose cut face lies within `radius` of the pivot.
        cutter = _place(_cylinder(figure_size * 8, 0.0, figure_size * 8), point, normal)
        for limit_index, limit in enumerate(_parse_list(cut.get("limits") or [], f"cuts[{index}].limits")):
            if not isinstance(limit, dict):
                raise ValueError(f"cuts[{index}].limits[{limit_index}] must be an object")
            limit_point = _vec(limit.get("point"), f"cuts[{index}].limits[{limit_index}].point")
            limit_normal = _unit(limit.get("normal"), f"cuts[{index}].limits[{limit_index}].normal")
            cutter = cutter ^ _place(_cylinder(figure_size * 8, 0.0, figure_size * 8), limit_point, limit_normal)
        region = body ^ cutter
        rest = body - cutter
        keep, back = [], []
        tol = max(figure_size * 1e-4, 1e-6)
        for piece in region.decompose():
            inside = _touching_plane(piece, point, normal, radius, tol)
            if inside and length < figure_size * 4:
                bounds = np.asarray(piece.bounding_box()).reshape(2, 3) if hasattr(piece, "bounding_box") else None
                if bounds is not None:
                    corners = np.array([[x, y, z] for x in bounds[:, 0] for y in bounds[:, 1] for z in bounds[:, 2]])
                    inside = float(np.min((corners - point) @ normal)) <= length
            (keep if inside else back).append(piece)
        if not keep:
            raise MeshOpExecutionError(
                f"cut {name!r} found nothing of {source!r} at that plane; check point, normal and radius"
            )
        child = keep[0]
        for piece in keep[1:]:
            child = child + piece
        # Pieces the plane crossed that are not this part (another limb) weld
        # back onto the source along their shared cut face.
        for piece in back:
            rest = rest + piece
        # Islands left floating on the source (a sliver of a hand fused to a
        # hip, a collar scrap stuck to the chin) go to whichever side they are
        # nearest, so no part carries a loose fragment of another.
        rest, child, moved = _settle_islands(rest, child)
        if moved:
            warnings.append(f"{moved} loose piece(s) of {source} moved to {name}")
        solids[source] = rest
        solids[name] = child
        parts[name] = None  # reserve the name; replaced below
        info = meta["parts"].setdefault(name, {})
        info.update({"parent": source, "pivot": point.tolist(), "axis": normal.tolist()})
        meta["parts"].setdefault(source, {}).setdefault("parent", None)
        done.append({"name": name, "from": source, "volume": round(float(child.volume()), 8)})

    out_parts = {}
    for name, mesh in parts.items():
        out_parts[name] = _from_manifold(solids[name]) if name in solids else mesh
    output = save_parts(out_parts, meta, _output(context, input_path, "cut"))
    context.progress(100, "Cut")
    return MeshOpResult(output, {"cuts": done, "methods": methods, "warnings": warnings, "parts": _summary(out_parts)})


# --------------------------------------------------------------------------- op: add_joint

JOINT_TYPES = ("ball", "swivel", "hinge", "ball_swivel")
DEFAULT_LIMITS = {
    "ball": {"cone_deg": 45, "twist_deg": 360},
    "swivel": {"twist_deg": 360},
    "hinge": {"min_deg": -5, "max_deg": 160},
    "ball_swivel": {"cone_deg": 30, "twist_deg": 360},
}


def _cut_face(child, pivot: np.ndarray, axis: np.ndarray, figure_size: float) -> tuple[np.ndarray, float]:
    """(centre, inscribed radius) of the child's cut face at this joint.

    The cut face is the flat cap facing back along `axis` on the joint plane;
    of its connected patches the one nearest the pivot is used. Its outline's
    centroid is the centre, and the outline's nearest distance to the centre is
    a radius that fits inside the face even when the limb is flat or oval, so
    joint hardware never pokes out of the sides.
    """
    trimesh = _trimesh()
    mesh = _from_manifold(child)
    tol = max(figure_size * 2e-3, 1e-5)
    along = (mesh.triangles_center - pivot) @ axis
    facing = mesh.face_normals @ axis
    cap = np.flatnonzero((np.abs(along) <= tol) & (facing < -0.99))
    if cap.size == 0:
        return pivot, figure_size * 0.02
    patch_mesh = mesh.submesh([cap], append=True)
    # Connected patches via scipy (trimesh would reach for networkx here).
    groups = trimesh.graph.connected_components(
        patch_mesh.face_adjacency, nodes=np.arange(len(patch_mesh.faces)), engine="scipy")
    best, best_distance = None, np.inf
    for group in groups:
        patch = patch_mesh.submesh([group], append=True)
        distance = float(np.linalg.norm(patch.vertices.mean(axis=0) - pivot))
        if distance < best_distance:
            best, best_distance = patch, distance
    edges = best.edges_sorted
    unique, counts = np.unique(edges, axis=0, return_counts=True)
    outline_ids = np.unique(unique[counts == 1])
    outline = best.vertices[outline_ids] if outline_ids.size else best.vertices
    # Area-weighted centre of the face itself (outline vertices can be uneven).
    weights = best.area_faces
    centre = (best.triangles_center * weights[:, None]).sum(axis=0) / max(weights.sum(), 1e-12)
    radius = float(np.min(np.linalg.norm(outline - centre, axis=1)))
    return centre, max(radius, figure_size * 1e-3)


def add_joint(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Build real toy-joint hardware between two parts of a parts file.

    ball:        ball on the child, matching socket (plus clearance) in the parent.
    swivel:      peg on the child with a retaining head; bore in the parent. Turns
                 on the joint axis like an action-figure swivel cut.
    hinge:       knuckle (a cylinder across the joint) on the child, a slot in the
                 parent, and a pin through both on `hinge_axis`.
    ball_swivel: ball for the bend plus a swivel peg below it (shoulders, hips).
    """
    joint_type = str(params.get("type", "ball"))
    if joint_type not in JOINT_TYPES:
        raise ValueError(f"type must be one of {JOINT_TYPES}")
    parent_name = str(params.get("parent") or "")
    child_name = str(params.get("child") or "")
    parts, meta = load_parts(input_path)
    for label, name in (("parent", parent_name), ("child", child_name)):
        if name not in parts:
            raise ValueError(f"{label} {name!r} is not a part; parts are {sorted(parts)}")
    recorded = meta["parts"].get(child_name, {})
    pivot = _vec(params.get("pivot") or recorded.get("pivot"), "pivot")
    axis = _unit(params.get("axis") or recorded.get("axis") or [0, 1, 0], "axis")
    figure_size = float(max(np.max(m.bounds[1] - m.bounds[0]) for m in parts.values()))
    resolution = int(params.get("voxel_resolution", 384))
    parent, parent_method = to_solid(parts[parent_name], resolution, True)
    child, child_method = to_solid(parts[child_name], resolution, True)

    centre, cap = _cut_face(child, pivot, axis, figure_size)
    if params.get("pivot") is None and bool(params.get("center_on_cut", True)):
        pivot = centre
    radius = float(params.get("radius") or 0) or cap * float(params.get("radius_ratio", 0.55))
    clearance = float(params.get("clearance") or 0) or radius * 0.04
    depth = float(params.get("depth") or 0) or radius * 1.6
    record: dict[str, Any] = {
        "name": str(params.get("name") or f"{child_name}_joint"),
        "type": joint_type, "parent": parent_name, "child": child_name,
        "pivot": pivot.tolist(), "axis": axis.tolist(),
        "radius": round(radius, 6), "clearance": round(clearance, 6),
        "limits": dict(DEFAULT_LIMITS[joint_type]),
    }

    if joint_type in ("ball", "ball_swivel"):
        ball_r = radius
        # Ball centre sits just inside the parent so the child's cap clears it.
        centre = pivot - axis * ball_r * 0.25
        ball = _sphere(ball_r).translate(centre.tolist())
        neck = _place(_cylinder(ball_r * 0.55, -ball_r * 0.25, ball_r * 0.6), pivot, axis)
        child = child + ball + neck
        parent = parent - _sphere(ball_r + clearance).translate(centre.tolist())
        parent = parent - _place(_cylinder(ball_r * 0.55 + clearance * 2, -ball_r * 0.25, ball_r), pivot, axis)
        record["ball_centre"] = centre.tolist()

    if joint_type in ("swivel", "ball_swivel"):
        peg_r = radius * (0.5 if joint_type == "ball_swivel" else 0.7)
        start = -depth - (radius * 0.5 if joint_type == "ball_swivel" else 0.0)
        head_t = peg_r * 0.35
        peg = _place(_cylinder(peg_r, start + head_t, 0.0), pivot, axis)
        head = _place(_cylinder(peg_r * 1.35, start, start + head_t), pivot, axis)
        child = child + peg + head
        bore = _place(_cylinder(peg_r + clearance, start + head_t - clearance, clearance), pivot, axis)
        pocket = _place(_cylinder(peg_r * 1.35 + clearance, start - clearance, start + head_t + clearance), pivot, axis)
        parent = parent - bore - pocket
        record["peg"] = {"radius": round(peg_r, 6), "depth": round(-start, 6)}

    if joint_type == "hinge":
        hinge_axis = params.get("hinge_axis")
        if hinge_axis is None:
            raise ValueError("hinge needs hinge_axis: the bend axis, across the limb")
        hinge = _unit(hinge_axis, "hinge_axis")
        hinge = hinge - axis * float(np.dot(hinge, axis))
        if np.linalg.norm(hinge) < 1e-6:
            raise ValueError("hinge_axis must not be parallel to the joint axis")
        hinge = hinge / np.linalg.norm(hinge)
        knuckle_r = radius
        width = float(params.get("width") or 0) or cap * 1.6
        centre = pivot - axis * knuckle_r * 0.6
        knuckle = _place(_cylinder(knuckle_r, -width / 2, width / 2), centre, hinge)
        tongue = _place(_cylinder(knuckle_r * 0.9, -knuckle_r * 0.6, 0.0), pivot, axis)
        child = child + (knuckle + tongue)
        slot = _place(_cylinder(knuckle_r + clearance, -width / 2 - clearance, width / 2 + clearance), centre, hinge)
        parent = parent - slot
        pin_r = knuckle_r * 0.3
        pin_len = width / 2 + knuckle_r * 1.6
        pin = _place(_cylinder(pin_r, -pin_len, pin_len), centre, hinge)
        parent = parent - _place(_cylinder(pin_r + clearance, -pin_len - clearance, pin_len + clearance), centre, hinge)
        child = child - _place(_cylinder(pin_r + clearance, -width, width), centre, hinge)
        pin_name = _unique(f"{record['name']}_pin", parts)
        parts[pin_name] = _from_manifold(pin ^ parent.hull() if bool(params.get("trim_pin", True)) else pin)
        meta["parts"][pin_name] = {"parent": parent_name, "pivot": centre.tolist(), "axis": hinge.tolist()}
        record.update({"hinge_axis": hinge.tolist(), "hinge_centre": centre.tolist(), "pin": pin_name,
                       "width": round(width, 6)})

    for label, solid_part in (("parent", parent), ("child", child)):
        if not _manifold_ok(solid_part):
            raise MeshOpExecutionError(f"the {label} came out empty or broken; try a smaller radius")
    parts[parent_name] = _from_manifold(parent)
    parts[child_name] = _from_manifold(child)
    meta["parts"].setdefault(child_name, {}).update({"parent": parent_name, "pivot": pivot.tolist(),
                                                      "axis": axis.tolist()})
    meta["joints"] = [j for j in meta["joints"] if j.get("name") != record["name"]] + [record]
    output = save_parts(parts, meta, _output(context, input_path, f"joint_{_safe(child_name)}"))
    context.progress(100, "Joint")
    return MeshOpResult(output, {"joint": record, "solids": {parent_name: parent_method, child_name: child_method}})


# --------------------------------------------------------------------------- op: replace_part

def replace_part(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Swap one part for a mesh from another file (a new head, a better hand),
    fitted to the old part's size and place. Joints and pivots are kept."""
    parts, meta = load_parts(input_path)
    name = str(params.get("part") or "")
    if name not in parts:
        raise ValueError(f"part {name!r} not found; parts are {sorted(parts)}")
    source = _workspace_file(context, params.get("mesh_path"), "mesh_path")
    new_parts, _ = load_parts(source)
    trimesh = _trimesh()
    new = trimesh.util.concatenate(list(new_parts.values())) if len(new_parts) > 1 else next(iter(new_parts.values()))
    old = parts[name]
    old_min, old_max = old.bounds
    new_min, new_max = new.bounds
    fit = str(params.get("fit", "height"))
    axis_index = {"x": 0, "y": 1, "z": 2}
    up = axis_index.get(str(params.get("up", "y")), 1)
    if fit == "height":
        scale = (old_max[up] - old_min[up]) / max(new_max[up] - new_min[up], 1e-9)
    elif fit == "bbox":
        scale = float(np.min((old_max - old_min) / np.maximum(new_max - new_min, 1e-9)))
    elif fit == "none":
        scale = 1.0
    else:
        raise ValueError("fit must be height, bbox or none")
    scale *= float(params.get("scale_factor", 1.0))
    new = new.copy()
    new.apply_scale(scale)
    new_min, new_max = new.bounds
    anchor = str(params.get("anchor", "bottom"))
    target = (old_min + old_max) / 2.0
    current = (new_min + new_max) / 2.0
    if anchor == "bottom":
        target[up], current[up] = old_min[up], new_min[up]
    elif anchor == "top":
        target[up], current[up] = old_max[up], new_max[up]
    elif anchor != "center":
        raise ValueError("anchor must be bottom, top or center")
    offset = _vec(params.get("offset") or [0, 0, 0], "offset")
    new.apply_translation(target - current + offset)
    parts[name] = new
    output = save_parts(parts, meta, _output(context, input_path, f"replaced_{_safe(name)}"))
    return MeshOpResult(output, {"part": name, "scale": round(float(scale), 6),
                                 "old_size": np.round(old_max - old_min, 5).tolist(),
                                 "new_size": np.round(new.extents, 5).tolist()})


# --------------------------------------------------------------------------- op: mirror_part

def mirror_part(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Copy a part mirrored across a plane (fix one hand, mirror it for the other)."""
    parts, meta = load_parts(input_path)
    name = str(params.get("part") or "")
    if name not in parts:
        raise ValueError(f"part {name!r} not found; parts are {sorted(parts)}")
    axis = {"x": 0, "y": 1, "z": 2}.get(str(params.get("axis", "x")))
    if axis is None:
        raise ValueError("axis must be x, y or z")
    plane = float(params.get("plane", 0.0))
    target = str(params.get("new_name") or "") or _unique(f"{name}_mirror", parts)
    replace = target in parts
    mirrored = parts[name].copy()
    matrix = np.eye(4)
    matrix[axis, axis] = -1.0
    matrix[axis, 3] = 2.0 * plane
    # trimesh flips the face winding itself when a transform mirrors.
    mirrored.apply_transform(matrix)
    if mirrored.is_volume and mirrored.volume < 0:
        mirrored.invert()
    parts[target] = mirrored
    info = dict(meta["parts"].get(name, {}))
    for key in ("pivot", "axis"):
        if key in info:
            vector = list(map(float, info[key]))
            vector[axis] = (2.0 * plane - vector[axis]) if key == "pivot" else -vector[axis]
            info[key] = vector
    if replace:
        info["parent"] = meta["parts"].get(target, {}).get("parent", info.get("parent"))
    meta["parts"][target] = info
    output = save_parts(parts, meta, _output(context, input_path, f"mirror_{_safe(target)}"))
    return MeshOpResult(output, {"part": target, "replaced": replace})


# --------------------------------------------------------------------------- op: assemble_parts

def assemble_parts(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Add parts from other files to this one (build a figure from separate parts).

    parts: [{"path": "<workspace file>", "name": "left_hand", "translate": [x,y,z],
             "rotate_deg": [rx,ry,rz], "scale": 1.0, "parent": "left_forearm", "pivot": [x,y,z]}]
    Rotation is applied about the new part's own centre, then scale, then translate.
    """
    entries = _parse_list(params.get("parts"), "parts")
    if not entries:
        raise ValueError("parts is required: a list of {path, name, translate, rotate_deg, scale}")
    parts, meta = load_parts(input_path)
    trimesh = _trimesh()
    added = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError("each part must be an object")
        source = _workspace_file(context, entry.get("path"), f"parts[{index}].path")
        loaded, _ = load_parts(source)
        mesh = trimesh.util.concatenate(list(loaded.values())) if len(loaded) > 1 else next(iter(loaded.values()))
        mesh = mesh.copy()
        centre = mesh.bounds.mean(axis=0)
        rx, ry, rz = np.radians(_vec(entry.get("rotate_deg") or [0, 0, 0], "rotate_deg"))
        rotation = trimesh.transformations.euler_matrix(rx, ry, rz, "sxyz")
        about = trimesh.transformations.translation_matrix(centre)
        mesh.apply_transform(about @ rotation @ np.linalg.inv(about))
        scale = float(entry.get("scale", 1.0))
        if scale != 1.0:
            mesh.apply_transform(about @ np.diag([scale, scale, scale, 1.0]) @ np.linalg.inv(about))
        mesh.apply_translation(_vec(entry.get("translate") or [0, 0, 0], "translate"))
        name = _unique(str(entry.get("name") or source.stem), parts)
        parts[name] = mesh
        info: dict[str, Any] = {"parent": entry.get("parent")}
        if entry.get("pivot") is not None:
            info["pivot"] = _vec(entry["pivot"], "pivot").tolist()
        meta["parts"][name] = info
        added.append(name)
    output = save_parts(parts, meta, _output(context, input_path, "assembled"))
    return MeshOpResult(output, {"added": added, "parts": _summary(parts)})


# --------------------------------------------------------------------------- op: remove_parts

def remove_parts(input_path: Path, params: Mapping[str, Any], context: MeshOpContext) -> MeshOpResult:
    """Delete named parts (and their joints) from a parts file."""
    names = [str(n) for n in _parse_list(params.get("parts"), "parts")]
    parts, meta = load_parts(input_path)
    missing = [n for n in names if n not in parts]
    if missing:
        raise ValueError(f"not parts: {missing}; parts are {sorted(parts)}")
    if len(names) >= len(parts):
        raise ValueError("that would remove every part")
    for name in names:
        parts.pop(name)
        meta["parts"].pop(name, None)
    meta["joints"] = [j for j in meta["joints"] if j.get("parent") not in names and j.get("child") not in names]
    output = save_parts(parts, meta, _output(context, input_path, "removed"))
    return MeshOpResult(output, {"removed": names, "parts": _summary(parts)})
