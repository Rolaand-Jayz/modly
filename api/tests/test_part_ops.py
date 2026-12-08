"""Part tools (services/mesh_ops/parts.py) on a small synthetic figure.

The figure: a 1.0-tall box torso, a head sphere on top and one arm (a
cylinder) sticking out along +X, unioned into a single closed mesh.
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import manifold3d  # noqa: F401
    import trimesh
    HAVE_DEPS = True
except ImportError:  # pragma: no cover
    HAVE_DEPS = False

if HAVE_DEPS:
    from services.mesh_ops import mesh_ops_registry
    from services.mesh_ops.parts import META_KEY, load_parts
    from services.mesh_ops.types import MeshOpContext


def _figure() -> "trimesh.Trimesh":
    import manifold3d as m3
    torso = m3.Manifold.cube([0.5, 1.0, 0.3], True)
    head = m3.Manifold.sphere(0.18, 48).translate([0, 0.68, 0])
    arm = m3.Manifold.cylinder(0.7, 0.07, 0.07, 32).transform(
        np.array([[0, 0, 1, 0.2], [0, 1, 0, 0.3], [-1, 0, 0, 0]], dtype=float)
    )
    solid = torso + head + arm
    out = solid.to_mesh()
    return trimesh.Trimesh(np.asarray(out.vert_properties)[:, :3], np.asarray(out.tri_verts), process=True)


@unittest.skipUnless(HAVE_DEPS, "needs trimesh and manifold3d")
class PartOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="part_ops_"))
        self.context = MeshOpContext(workspace_dir=self.tmp, temp_dir=self.tmp)
        self.figure = self.tmp / "figure.glb"
        mesh = _figure()
        image = trimesh.visual.material.PBRMaterial(baseColorFactor=[1.0, 0.0, 0.0, 1.0])
        mesh.visual = trimesh.visual.TextureVisuals(
            uv=np.zeros((len(mesh.vertices), 2)), material=image)
        scene = trimesh.Scene()
        scene.add_geometry(mesh, node_name="figure", geom_name="figure")
        scene.export(str(self.figure))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_op(self, op_id, path, **params):
        context = MeshOpContext(workspace_dir=self.tmp, temp_dir=self.tmp,
                                output_path=self.tmp / f"{op_id}_{len(list(self.tmp.iterdir()))}.glb")
        return mesh_ops_registry.run(op_id, path, params, context)

    def cut_figure(self):
        return self.run_op("cut_parts", self.figure, cuts=[
            {"name": "head", "point": [0, 0.5, 0], "normal": [0, 1, 0], "radius": 0.3},
            {"name": "arm", "from": "figure", "point": [0.32, 0.3, 0], "normal": [1, 0, 0], "radius": 0.15},
        ])

    def test_ops_are_registered_and_offered_to_the_agent(self):
        ids = {op.id for op in mesh_ops_registry}
        for op_id in ("to_clay", "list_parts", "make_solid", "split_parts", "cut_parts", "add_joint",
                      "replace_part", "mirror_part", "assemble_parts", "remove_parts"):
            self.assertIn(op_id, ids)
            self.assertIsNotNone(mesh_ops_registry.get(op_id).agent)

    def test_to_clay_drops_textures_and_keeps_geometry(self):
        result = self.run_op("to_clay", self.figure)
        loaded = trimesh.load(str(result.file_path))
        geom = next(iter(loaded.geometry.values()))
        self.assertEqual(geom.visual.material.name, "clay")
        self.assertIsNone(getattr(geom.visual.material, "baseColorTexture", None))
        self.assertEqual(result.details["textures_removed"], 1)
        self.assertAlmostEqual(float(geom.extents[1]), 1.36, delta=0.01)  # torso -0.5 to head top 0.86

    def test_cut_parts_makes_closed_parts_with_pivots(self):
        result = self.cut_figure()
        parts, meta = load_parts(result.file_path)
        self.assertEqual(set(parts), {"figure", "head", "arm"})
        for name, mesh in parts.items():
            self.assertTrue(mesh.is_watertight, name)
        np.testing.assert_allclose(meta["parts"]["head"]["pivot"], [0, 0.5, 0])
        self.assertEqual(meta["parts"]["arm"]["parent"], "figure")
        # The head is the sphere above the torso; the arm is past x=0.25.
        self.assertGreater(parts["head"].bounds[0][1], 0.49)
        self.assertGreater(parts["arm"].bounds[0][0], 0.31)
        self.assertAlmostEqual(parts["arm"].bounds[1][0], 0.9, delta=0.01)
        total = sum(m.volume for m in parts.values())
        self.assertAlmostEqual(total, _figure().volume, delta=_figure().volume * 0.01)

    def test_cut_needs_something_at_the_plane(self):
        with self.assertRaises(Exception):
            self.run_op("cut_parts", self.figure, cuts=[{"name": "x", "point": [5, 5, 5], "normal": [1, 0, 0], "radius": 0.01}])

    def test_each_joint_type_builds_closed_parts_and_records_the_joint(self):
        cut = self.cut_figure().file_path
        for joint_type, extra in (("ball", {}), ("swivel", {}), ("ball_swivel", {}),
                                  ("hinge", {"hinge_axis": [0, 0, 1]})):
            with self.subTest(joint_type):
                result = self.run_op("add_joint", cut, parent="figure", child="arm", type=joint_type, **extra)
                parts, meta = load_parts(result.file_path)
                for name in ("figure", "arm"):
                    self.assertTrue(parts[name].is_watertight, f"{joint_type} {name}")
                joint = meta["joints"][-1]
                self.assertEqual((joint["type"], joint["parent"], joint["child"]), (joint_type, "figure", "arm"))
                self.assertGreater(joint["radius"], 0.02)
                self.assertLess(joint["radius"], 0.07)
                if joint_type == "hinge":
                    self.assertIn(joint["pin"], parts)
                    self.assertTrue(parts[joint["pin"]].is_watertight)
                # The child and parent must not overlap (moving parts with clearance).
                import manifold3d as m3
                a = m3.Manifold(m3.Mesh(vert_properties=parts["figure"].vertices.astype(np.float32),
                                        tri_verts=parts["figure"].faces.astype(np.uint32)))
                b = m3.Manifold(m3.Mesh(vert_properties=parts["arm"].vertices.astype(np.float32),
                                        tri_verts=parts["arm"].faces.astype(np.uint32)))
                self.assertLess((a ^ b).volume(), 1e-7, joint_type)

    def test_parts_file_keeps_pivots_as_node_origins(self):
        cut = self.cut_figure().file_path
        scene = trimesh.load(str(cut))
        matrix, _ = scene.graph["arm"]
        np.testing.assert_allclose(matrix[:3, 3], [0.32, 0.3, 0], atol=1e-6)
        self.assertIn(META_KEY, scene.metadata)

    def test_replace_mirror_assemble_remove(self):
        cut = self.cut_figure().file_path
        new_head = self.tmp / "new_head.glb"
        trimesh.creation.box([2.0, 4.0, 2.0]).export(str(new_head))
        replaced = self.run_op("replace_part", cut, part="head", mesh_path="new_head.glb", scale_factor=1.0)
        parts, _ = load_parts(replaced.file_path)
        self.assertAlmostEqual(parts["head"].extents[1], 0.18 + 0.18 - 0.0, delta=0.05)
        self.assertAlmostEqual(parts["head"].bounds[0][1], 0.5, delta=0.01)

        mirrored = self.run_op("mirror_part", cut, part="arm", new_name="left_arm")
        parts, meta = load_parts(mirrored.file_path)
        self.assertAlmostEqual(parts["left_arm"].bounds[0][0], -0.9, delta=0.01)
        self.assertTrue(parts["left_arm"].is_watertight)
        self.assertGreater(parts["left_arm"].volume, 0)
        self.assertAlmostEqual(meta["parts"]["left_arm"]["pivot"][0], -0.32)

        assembled = self.run_op("assemble_parts", cut, parts=[
            {"path": "new_head.glb", "name": "hat", "translate": [0, 1.5, 0], "scale": 0.1, "parent": "head"}])
        parts, meta = load_parts(assembled.file_path)
        self.assertIn("hat", parts)
        self.assertEqual(meta["parts"]["hat"]["parent"], "head")

        removed = self.run_op("remove_parts", assembled.file_path, parts=["hat"])
        parts, _ = load_parts(removed.file_path)
        self.assertNotIn("hat", parts)

    def test_list_parts_and_split_parts(self):
        cut = self.cut_figure().file_path
        report = self.run_op("list_parts", cut).details
        self.assertEqual({row["name"] for row in report["parts"]}, {"figure", "head", "arm"})
        # Two separate boxes in one mesh split into two parts, each also saved alone.
        two = trimesh.util.concatenate([trimesh.creation.box(), trimesh.creation.box().apply_translation([3, 0, 0])])
        path = self.tmp / "two.glb"
        two.export(str(path))
        result = self.run_op("split_parts", path, min_faces=1)
        self.assertEqual(len(result.details["parts"]), 2)
        self.assertEqual(len(result.details["files"]), 2)

    def test_make_solid_closes_an_open_mesh(self):
        box = trimesh.creation.box()
        box.update_faces(np.arange(len(box.faces)) != 0)  # punch a hole
        path = self.tmp / "open.glb"
        box.export(str(path))
        result = self.run_op("make_solid", path)
        parts, _ = load_parts(result.file_path)
        self.assertTrue(next(iter(parts.values())).is_watertight)
        self.assertIn(next(iter(result.details["methods"].values())), ("repaired", "voxel remesh (384)", "as-is"))


if __name__ == "__main__":
    unittest.main()
