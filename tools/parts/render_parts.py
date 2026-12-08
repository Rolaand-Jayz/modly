"""Render a Modly parts file (one glTF node per part) to check cuts and joints.

    blender -b -P render_parts.py -- <parts.glb> <out_prefix> [pose.json]

Writes <out_prefix>_front/_side/_back/_q.png (orthographic, workbench shading,
one colour per part). Parts are parented as the file's `modly_parts` metadata
says, so posing a parent moves its children. pose.json is optional:
{"<part>": [rx, ry, rz]} in degrees, world axes, about the part's pivot (its
node origin), e.g. {"head": [0, 0, 30], "L_forearm": [70, 0, 0]}.
Expects a figure about 1.9 units tall, Y up in glTF, facing +Z.
"""
import bpy, sys, json, struct, math, colorsys
from mathutils import Vector, Matrix, Euler
argv = sys.argv[sys.argv.index("--") + 1:]
src, prefix = argv[0], argv[1]
pose = json.loads(open(argv[2]).read()) if len(argv) > 2 else {}
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=src)
raw = open(src, "rb").read(); n = struct.unpack("<I", raw[12:16])[0]; gltf = json.loads(raw[20:20 + n])
meta = (gltf["scenes"][0].get("extras") or {}).get("modly_parts", {})
objs = {o.name: o for o in bpy.data.objects if o.type == "MESH"}
# glTF nodes import as objects named after the node; meshes keep origins on pivots.
for name, info in meta.get("parts", {}).items():
    par = info.get("parent")
    if name in objs and par in objs:
        child = objs[name]; mw = child.matrix_world.copy()
        child.parent = objs[par]; child.matrix_world = mw
bpy.context.view_layer.update()
for i, o in enumerate(sorted(objs)):
    mat = bpy.data.materials.new(o); h = (i * 0.618) % 1.0
    r, g, b = colorsys.hsv_to_rgb(h, 0.35, 0.9); mat.diffuse_color = (r, g, b, 1)
    objs[o].data.materials.clear(); objs[o].data.materials.append(mat)
# Pose: {part: [rx, ry, rz] degrees in world axes about the part's pivot}
for name, rot in pose.items():
    o = objs.get(name)
    if not o: continue
    pivot = o.matrix_world.translation.copy()
    R = Euler([math.radians(a) for a in rot]).to_matrix().to_4x4()
    o.matrix_world = Matrix.Translation(pivot) @ R @ Matrix.Translation(-pivot) @ o.matrix_world
    bpy.context.view_layer.update()
sc = bpy.context.scene
sc.render.engine = "BLENDER_WORKBENCH"; sc.display.shading.light = "STUDIO"; sc.display.shading.color_type = "MATERIAL"
sc.display.shading.show_cavity = True
sc.render.resolution_x, sc.render.resolution_y = 700, 1000
world = bpy.data.worlds.new("w"); sc.world = world; world.color = (0.18, 0.18, 0.2)
cam = bpy.data.objects.new("cam", bpy.data.cameras.new("cam")); sc.collection.objects.link(cam); sc.camera = cam
cam.data.type = "ORTHO"; cam.data.ortho_scale = 2.15
# Blender imports glTF Y-up as Z-up; figure front faces -Y.
views = {"front": (0, -5, 0.95, 90, 0, 0), "side": (5, 0, 0.95, 90, 0, 90), "back": (0, 5, 0.95, 90, 0, 180),
         "q": (3.5, -3.5, 1.2, 82, 0, 45)}
for vname, (x, y, z, rx, ry, rz) in views.items():
    cam.location = (x, y, z); cam.rotation_euler = (math.radians(rx), math.radians(ry), math.radians(rz))
    sc.render.filepath = f"{prefix}_{vname}.png"; bpy.ops.render.render(write_still=True)
