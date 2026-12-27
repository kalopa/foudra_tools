#
# viz.py: render an STL to a PNG with Blender, in the scene render.blend.
#
# After Nophead's viz.py and render.blend from the Mendel90 docs
# (https://github.com/nophead/Mendel90), brought up to date for the
# Blender 2.8+ Python API (tested on 5.1). Run by add-prints.py, or by
# hand:
#
#    blender -b render.blend --python viz.py -- part.stl part.png \
#            [--colour 0.8,0.34,0] [--size 50] [--samples 64]
#
# The part is centred on the floor, coloured with the scene's "abs"
# material (or --colour, as linear RGB 0-1), and the camera stands back
# far enough to see all of it.
#
import argparse
import sys

import bpy


def load_stl(path, mat, colour):
    if hasattr(bpy.ops.wm, "stl_import"):    # Blender 4.2+
        bpy.ops.wm.stl_import(filepath=path)
    else:
        bpy.ops.import_mesh.stl(filepath=path)
    ob = bpy.context.selected_objects[0]
    bpy.ops.object.select_all(action="DESELECT")
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob
    # Centre it, and stand it on the floor.
    bpy.ops.object.origin_set(type="ORIGIN_GEOMETRY", center="BOUNDS")
    z = ob.dimensions[2]
    ob.location = (0, 0, z / 2.0)
    m = bpy.data.materials[mat]
    if colour:
        m = m.copy()
        rgba = (*colour, 1.0)
        m.diffuse_color = rgba
        if m.use_nodes:
            for node in m.node_tree.nodes:
                inp = node.inputs.get("Base Color") or node.inputs.get("Color")
                if inp is not None and not inp.is_linked:
                    inp.default_value = rgba
    ob.data.materials.clear()
    ob.data.materials.append(m)
    return ob


def place_camera(ob):
    d = ob.dimensions
    far = max(d[0] * 0.75, d[1] * 0.75, d[2])
    bpy.data.objects["target"].location = (0, 0, d[2] / 3.0)
    bpy.data.objects["Camera"].location.x = far * 2.4


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[-2:]
    ap = argparse.ArgumentParser(prog="viz.py")
    ap.add_argument("stl")
    ap.add_argument("png")
    ap.add_argument("--material", default="abs", help="material in render.blend")
    ap.add_argument("--colour", default=None, help="r,g,b in 0-1, replacing the material's colour")
    ap.add_argument("--size", type=int, default=None, help="percent of the scene's 1600x1200")
    ap.add_argument("--samples", type=int, default=None, help="Cycles samples")
    args = ap.parse_args(argv)

    scene = bpy.context.scene
    if args.size:
        scene.render.resolution_percentage = args.size
    if args.samples and scene.render.engine == "CYCLES":
        scene.cycles.samples = args.samples
    colour = tuple(float(c) for c in args.colour.split(",")) if args.colour else None

    ob = load_stl(args.stl, args.material, colour)
    place_camera(ob)
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = args.png
    bpy.ops.render.render(write_still=True)


main()
