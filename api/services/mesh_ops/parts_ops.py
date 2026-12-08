"""Registry entries for the part tools in parts.py (clay, solids, cuts, joints)."""

import json

from .parts import (
    CLAY_DEFAULT, JOINT_TYPES, add_joint, assemble_parts, cut_parts, list_parts, make_solid,
    mirror_part, remove_parts, replace_part, split_parts, to_clay,
)
from .types import AgentTool, MeshOp


def _json_result(response):
    return json.dumps(response, indent=1)[:6000]


VOXEL_PARAMS = (
    {"id": "voxel_fallback", "label": "Allow Voxel Remesh", "type": "boolean", "default": True,
     "tooltip": "If a part cannot be closed by repair, rebuild it from voxels (always closed, "
                "but detail finer than one voxel is softened)."},
    {"id": "voxel_resolution", "label": "Voxel Resolution", "type": "int", "default": 384,
     "min": 64, "max": 1024, "tooltip": "Voxels across the part's longest side."},
)

PART_OPS = (
    MeshOp(
        id="to_clay",
        label="Back to Clay",
        params_schema=(
            {"id": "color", "label": "Clay Colour", "type": "string", "default": CLAY_DEFAULT,
             "tooltip": "Hex colour of the plain material."},
            {"id": "roughness", "label": "Roughness", "type": "float", "default": 0.85,
             "min": 0.0, "max": 1.0},
        ),
        fn=to_clay,
        category="parts",
        agent=AgentTool(
            description=(
                "Remove every texture, vertex colour and material from a model and give it one plain "
                "clay material. Geometry, parts and pivots are unchanged. Use it when a texture "
                "'colours outside the lines' and you want the bare sculpt."
            ),
            params={"color": "Hex colour, default a warm light grey."},
        ),
    ),
    MeshOp(
        id="list_parts",
        label="List Parts",
        params_schema=(),
        fn=list_parts,
        category="parts",
        agent=AgentTool(
            description=(
                "List the parts (scene nodes) of a model: name, faces, closed or not, bounds, centre, "
                "size, plus recorded pivots and joints. Read-only. Y is up."
            ),
            format_result=_json_result,
        ),
    ),
    MeshOp(
        id="make_solid",
        label="Make Solid",
        params_schema=VOXEL_PARAMS,
        fn=make_solid,
        category="parts",
        agent=AgentTool(
            description=(
                "Close every part into a watertight solid (weld, then repair, then voxel remesh as a "
                "last resort). Reports which method each part needed."
            ),
        ),
    ),
    MeshOp(
        id="split_parts",
        label="Split Parts",
        params_schema=(
            {"id": "mode", "label": "Mode", "type": "select", "default": "components",
             "options": [{"value": "components", "label": "Connected pieces"},
                         {"value": "nodes", "label": "Existing parts only"}]},
            {"id": "min_faces", "label": "Min Faces", "type": "int", "default": 200, "min": 1, "max": 100000,
             "tooltip": "Pieces smaller than this are dropped as specks."},
            {"id": "export_each", "label": "One File Per Part", "type": "boolean", "default": True},
        ),
        fn=split_parts,
        category="parts",
        agent=AgentTool(
            description=(
                "Split a model into parts: each connected piece becomes its own part (mode=components), "
                "and optionally each part is also written as its own GLB (listed in 'files'). "
                "Use on Rodin part-split downloads or on figures built from separate pieces."
            ),
            params={"mode": "components or nodes", "min_faces": "Drop pieces smaller than this."},
        ),
    ),
    MeshOp(
        id="cut_parts",
        label="Cut Parts at Joints",
        params_schema=(
            {"id": "cuts", "label": "Cuts", "type": "json", "default": [],
             "tooltip": "List of {name, from, point, normal, radius, length, limits}."},
            *VOXEL_PARAMS,
        ),
        fn=cut_parts,
        category="parts",
        agent=AgentTool(
            description=(
                "Cut closed, capped rigid parts off a figure at joint planes (action-figure style). "
                "Each cut: name (new part), from (part to cut, default the biggest), point (pivot on "
                "the joint plane), normal (points into the new part, e.g. down the arm), radius (limits "
                "the cut to a cylinder around the axis so it does not slice other limbs; about 1.5x the "
                "limb's half-width), length (how far along the axis, default whole figure), limits (optional "
                "extra planes [{point, normal}] keeping only their normal side, e.g. above the hips so a "
                "hanging arm's cut does not catch the thigh). Cuts run in "
                "order, so cut the upper arm off the body first, then the forearm off the upper arm. "
                "Each new part's origin is its pivot. Use list_parts first to read sizes."
            ),
            params={"cuts": "JSON list of cuts, see description."},
            required=("cuts",),
            format_result=_json_result,
        ),
    ),
    MeshOp(
        id="add_joint",
        label="Add Toy Joint",
        params_schema=(
            {"id": "parent", "label": "Parent Part", "type": "string", "default": ""},
            {"id": "child", "label": "Child Part", "type": "string", "default": ""},
            {"id": "type", "label": "Joint", "type": "select", "default": "ball",
             "options": [{"value": t, "label": t.replace("_", " ").title()} for t in JOINT_TYPES]},
            {"id": "name", "label": "Joint Name", "type": "string", "default": ""},
            {"id": "pivot", "label": "Pivot", "type": "json", "default": None,
             "tooltip": "[x,y,z]; default: the child's recorded pivot."},
            {"id": "axis", "label": "Axis", "type": "json", "default": None,
             "tooltip": "[x,y,z] from parent into child; default: the child's recorded axis."},
            {"id": "hinge_axis", "label": "Hinge Axis", "type": "json", "default": None,
             "tooltip": "[x,y,z] bend axis for hinges (across the limb)."},
            {"id": "center_on_cut", "label": "Centre On Cut", "type": "boolean", "default": True,
             "tooltip": "Without an explicit pivot, put the joint at the centre of the cut face."},
            {"id": "radius", "label": "Radius", "type": "float", "default": 0.0, "min": 0.0, "max": 100.0,
             "tooltip": "0 = radius_ratio x the largest circle that fits in the cut face."},
            {"id": "radius_ratio", "label": "Radius Ratio", "type": "float", "default": 0.55,
             "min": 0.1, "max": 0.95},
            {"id": "clearance", "label": "Clearance", "type": "float", "default": 0.0, "min": 0.0, "max": 10.0,
             "tooltip": "Gap between moving surfaces; 0 = 4% of the radius."},
            {"id": "depth", "label": "Peg Depth", "type": "float", "default": 0.0, "min": 0.0, "max": 100.0},
            {"id": "width", "label": "Hinge Width", "type": "float", "default": 0.0, "min": 0.0, "max": 100.0},
            {"id": "trim_pin", "label": "Trim Pin Flush", "type": "boolean", "default": True},
            {"id": "voxel_resolution", "label": "Voxel Resolution", "type": "int", "default": 384,
             "min": 64, "max": 1024},
        ),
        fn=add_joint,
        category="parts",
        agent=AgentTool(
            description=(
                "Build real toy-joint hardware between two parts made by cut_parts, like a classic "
                "3.75-inch action figure: ball (ball on the child, socket in the parent: necks, "
                "wrists), swivel (peg with a retaining head and a bore: waist, thigh, bicep, boot "
                "tops), hinge (knuckle, slot and a separate pin part across hinge_axis: elbows, knees), "
                "ball_swivel (ball plus a swivel peg: shoulders, hips). Records pivot, axes and limits "
                "in the file so the engine can rebuild the hierarchy."
            ),
            params={
                "parent": "Part the joint is socketed into (e.g. torso).",
                "child": "Part that moves (e.g. head).",
                "type": "ball, swivel, hinge or ball_swivel.",
                "hinge_axis": "For hinge: [x,y,z] bend axis across the limb (elbow: left-right).",
            },
            required=("parent", "child", "type"),
            format_result=_json_result,
        ),
    ),
    MeshOp(
        id="replace_part",
        label="Replace Part",
        params_schema=(
            {"id": "part", "label": "Part", "type": "string", "default": ""},
            {"id": "mesh_path", "label": "New Mesh", "type": "string", "default": "",
             "tooltip": "Workspace path of the replacement (e.g. a new head)."},
            {"id": "fit", "label": "Fit", "type": "select", "default": "height",
             "options": [{"value": "height", "label": "Same height"},
                         {"value": "bbox", "label": "Fit inside old box"},
                         {"value": "none", "label": "Keep size"}]},
            {"id": "scale_factor", "label": "Extra Scale", "type": "float", "default": 1.0,
             "min": 0.05, "max": 20.0},
            {"id": "anchor", "label": "Anchor", "type": "select", "default": "bottom",
             "options": [{"value": "bottom", "label": "Bottom"}, {"value": "center", "label": "Centre"},
                         {"value": "top", "label": "Top"}]},
            {"id": "up", "label": "Up Axis", "type": "select", "default": "y",
             "options": [{"value": "x", "label": "X"}, {"value": "y", "label": "Y"}, {"value": "z", "label": "Z"}]},
            {"id": "offset", "label": "Offset", "type": "json", "default": [0, 0, 0]},
        ),
        fn=replace_part,
        category="parts",
        agent=AgentTool(
            description=(
                "Swap one part for a mesh from another workspace file (a new head, a better hand), "
                "scaled to the old part (fit=height or bbox, times scale_factor) and placed on it "
                "(anchor bottom/center/top plus offset). Keeps the part's name, pivot and joints."
            ),
            params={"part": "Part to replace.", "mesh_path": "Workspace path of the new mesh.",
                    "scale_factor": "Extra scale, e.g. 1.22 for +22%.", "offset": "[x,y,z] nudge."},
            required=("part", "mesh_path"),
        ),
    ),
    MeshOp(
        id="mirror_part",
        label="Mirror Part",
        params_schema=(
            {"id": "part", "label": "Part", "type": "string", "default": ""},
            {"id": "new_name", "label": "New Name", "type": "string", "default": "",
             "tooltip": "An existing name replaces that part (e.g. mirror right_hand onto left_hand)."},
            {"id": "axis", "label": "Mirror Axis", "type": "select", "default": "x",
             "options": [{"value": "x", "label": "X"}, {"value": "y", "label": "Y"}, {"value": "z", "label": "Z"}]},
            {"id": "plane", "label": "Plane Position", "type": "float", "default": 0.0,
             "min": -1000.0, "max": 1000.0},
        ),
        fn=mirror_part,
        category="parts",
        agent=AgentTool(
            description=(
                "Copy a part mirrored across a plane (default x=0, the figure's centre line). Give "
                "new_name an existing part to replace it, e.g. fix the right hand then mirror it "
                "onto left_hand."
            ),
            required=("part",),
        ),
    ),
    MeshOp(
        id="assemble_parts",
        label="Assemble Parts",
        params_schema=(
            {"id": "parts", "label": "Parts", "type": "json", "default": [],
             "tooltip": "List of {path, name, translate, rotate_deg, scale, parent, pivot}."},
        ),
        fn=assemble_parts,
        category="parts",
        agent=AgentTool(
            description=(
                "Add parts from other workspace files into this model (build a figure from parts "
                "generated one at a time). Each entry: path, name, translate [x,y,z], rotate_deg, "
                "scale, parent, pivot."
            ),
            required=("parts",),
            format_result=_json_result,
        ),
    ),
    MeshOp(
        id="remove_parts",
        label="Remove Parts",
        params_schema=(
            {"id": "parts", "label": "Parts", "type": "json", "default": []},
        ),
        fn=remove_parts,
        category="parts",
        agent=AgentTool(
            description="Delete named parts (and their joints) from a model.",
            required=("parts",),
        ),
    ),
)
