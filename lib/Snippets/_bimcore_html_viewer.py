# -*- coding: utf-8 -*-

# Imports
#==================================================
from Autodesk.Revit.DB import *
import json
import clr
clr.AddReference('System')
clr.AddReference('System.IO.Compression')
from System import Array, Buffer, Byte, Convert, Int32, Single
from System.Collections.Generic import List
from System.IO import File, MemoryStream, StreamWriter
from System.IO.Compression import CompressionMode, GZipStream
from System.Text import Encoding, UTF8Encoding

# Variables
#==================================================
FEET_TO_METERS   = 0.3048
LEVEL_OF_DETAIL  = 4                 # Tessellation quality of curved faces (0-15)
PLAN_EXTRA_DEPTH = 4.0               # Feet. Revit also shows floors up to 4' below the bottom of the view range
DATA_PLACEHOLDER = '<!--BIMMING_DATA-->'
BASE64_CHUNK     = 3 * 16 * 1024 * 1024  # Bytes per <script> tag (multiple of 3, so there is no padding in between)

# Reusable Snippets

class MeshExportContext(IExportContext):
    """Collects the triangles that Revit sends for a 3D view, grouped by colour.

    Coordinates are stored in meters and relative to the first vertex (self.origin), so that
    models far away from the internal origin do not lose precision.

    Args:
        on_element (function): Called with the number of elements processed. Return True to cancel.
    """

    def __init__(self, on_element=None):
        self.on_element    = on_element
        self.origin        = None
        self.positions     = List[Single]()
        self.materials     = []          # [r, g, b, opacity]
        self.indices       = []          # One List[Int32] per material
        self.segments      = []          # One list of [element, start] per material
        self.errors        = 0
        self.last_error    = None
        self.cancelled     = False
        self._material_ids = {}
        self._material     = None
        self._element      = 0
        self._transforms   = [Transform.Identity]

    # Process
    def Start(self):
        return True

    def Finish(self):
        pass

    def IsCanceled(self):
        return self.cancelled

    def OnViewBegin(self, node):
        node.LevelOfDetail = LEVEL_OF_DETAIL
        return RenderNodeAction.Proceed

    def OnViewEnd(self, element_id):
        pass

    def OnElementBegin(self, element_id):
        self._element += 1
        self._material = None
        if self.on_element and self.on_element(self._element):
            self.cancelled = True
            return RenderNodeAction.Skip
        return RenderNodeAction.Proceed

    def OnElementEnd(self, element_id):
        pass

    # Transforms (families and links can be nested)
    def OnInstanceBegin(self, node):
        self._transforms.append(self._transforms[-1].Multiply(node.GetTransform()))
        return RenderNodeAction.Proceed

    def OnInstanceEnd(self, node):
        self._transforms.pop()

    def OnLinkBegin(self, node):
        self._transforms.append(self._transforms[-1].Multiply(node.GetTransform()))
        return RenderNodeAction.Proceed

    def OnLinkEnd(self, node):
        self._transforms.pop()

    # Not needed
    def OnFaceBegin(self, node):
        return RenderNodeAction.Proceed

    def OnFaceEnd(self, node):
        pass

    def OnRPC(self, node):
        pass

    def OnLight(self, node):
        pass

    # Geometry
    def OnMaterial(self, node):
        try:
            color   = node.Color
            opacity = round(1.0 - node.Transparency, 2)
            if color and color.IsValid:
                self._material = self._get_material(color.Red, color.Green, color.Blue, opacity)
            else:
                self._material = self._get_material(190, 190, 190, opacity)
        except Exception:
            self._material = None  # Default grey

    def OnPolymesh(self, node):
        # An exception raised here would go through Revit's native code, so it is reported at the end instead
        try:
            self._add_polymesh(node)
        except Exception as ex:
            self.errors += 1
            self.last_error = str(ex)

    def _get_material(self, red, green, blue, opacity):
        """Returns the index of the colour, adding it if it is new."""
        key = (int(red), int(green), int(blue), float(opacity))
        if key not in self._material_ids:
            self._material_ids[key] = len(self.materials)
            self.materials.append(list(key))
            self.indices.append(List[Int32]())
            self.segments.append([])
        return self._material_ids[key]

    def _add_polymesh(self, node):
        facets = [(f.V1, f.V2, f.V3) for f in node.GetFacets()]
        points = list(node.GetPoints())
        if not facets or not points:
            return

        transform = self._transforms[-1]
        flip      = is_winding_reversed(node, facets, points) != (transform.Determinant < 0)
        world     = [transform.OfPoint(p) for p in points]

        if self.origin is None:
            self.origin = world[0]
        ox, oy, oz = self.origin.X, self.origin.Y, self.origin.Z

        if self._material is None:
            self._material = self._get_material(190, 190, 190, 1.0)
        indices  = self.indices[self._material]
        segments = self.segments[self._material]
        if not segments or segments[-1][0] != self._element:
            segments.append([self._element, indices.Count])

        first = self.positions.Count // 3
        add   = self.positions.Add
        for p in world:
            add((p.X - ox) * FEET_TO_METERS)
            add((p.Y - oy) * FEET_TO_METERS)
            add((p.Z - oz) * FEET_TO_METERS)

        add = indices.Add
        for v1, v2, v3 in facets:
            add(first + v1)
            add(first + (v3 if flip else v2))
            add(first + (v2 if flip else v3))

    # Results
    @property
    def triangle_count(self):
        return sum(i.Count for i in self.indices) // 3

    def get_buffers(self):
        """Returns the positions, indices and segments (material, element, start, count) as byte arrays."""
        all_indices, all_segments = List[Int32](), List[Int32]()
        for material, indices in enumerate(self.indices):
            offset   = all_indices.Count
            segments = self.segments[material]
            for i, (element, start) in enumerate(segments):
                end = segments[i + 1][1] if i + 1 < len(segments) else indices.Count
                for value in (material, element, offset + start, end - start):
                    all_segments.Add(value)
            all_indices.AddRange(indices)

        return {
            'positions': to_bytes(self.positions, Single),
            'indices':   to_bytes(all_indices, Int32),
            'segments':  to_bytes(all_segments, Int32),
        }


def is_winding_reversed(node, facets, points):
    """Checks whether the facets of a polymesh go against its normals. A polymesh is a single face, so
    the first facet with an area is enough."""
    for i, (v1, v2, v3) in enumerate(facets):
        a, b, c = points[v1], points[v2], points[v3]
        cross = (b - a).CrossProduct(c - a)
        if cross.GetLength() < 1e-9:
            continue
        if node.DistributionOfNormals == DistributionOfNormals.AtEachPoint:
            normal = node.GetNormal(v1)
        elif node.DistributionOfNormals == DistributionOfNormals.OnEachFacet:
            normal = node.GetNormal(i)
        else:
            normal = node.GetNormal(0)
        return cross.DotProduct(normal) < 0
    return False


def get_plan_plane_elevation(view, plane):
    """Returns the elevation (internal coordinates) of a View Range plane, or None if it is unlimited.

    Level.ProjectElevation is used because Level.Elevation depends on the Elevation Base of the level type.
    """
    view_range = view.GetViewRange()
    level_id   = view_range.GetLevelId(plane)
    level      = view.GenLevel

    if level_id == PlanViewRange.Unlimited or level is None:
        return None
    if level_id == PlanViewRange.LevelAbove or level_id == PlanViewRange.LevelBelow:
        levels = FilteredElementCollector(view.Document).OfClass(Level).ToElements()
        base   = level.ProjectElevation
        if level_id == PlanViewRange.LevelAbove:
            others = sorted([l for l in levels if l.ProjectElevation > base + 1e-6], key=lambda l: l.ProjectElevation)
        else:
            others = sorted([l for l in levels if l.ProjectElevation < base - 1e-6], key=lambda l: -l.ProjectElevation)
        if not others:
            return None
        level = others[0]
    elif level_id != PlanViewRange.Current:
        level = view.Document.GetElement(level_id)
        if level is None:
            return None
    return level.ProjectElevation + view_range.GetOffset(plane)


def can_cut_model(view):
    """Checks whether a view can be used to cut the model in the HTML viewer.

    Ceiling plans and structural plans that look up are left out: they are mirrored views.
    """
    if view.IsTemplate:
        return False
    if view.ViewType in [ViewType.FloorPlan, ViewType.AreaPlan, ViewType.EngineeringPlan]:
        return view.ViewDirection.Z > 0.5
    if view.ViewType in [ViewType.Section, ViewType.Elevation, ViewType.Detail]:
        return True
    return view.ViewType == ViewType.ThreeD and view.IsSectionBoxActive


def _vector(v):
    return [v.X, v.Y, v.Z]


def _frame(center, axes, minimum, maximum, origin):
    """Creates a box (meters). None in minimum / maximum means that the side has no limit."""
    def scale(values):
        return [None if v is None else v * FEET_TO_METERS for v in values]
    return {'o':    scale(_vector(center - origin)),
            'a':    [_vector(a) for a in axes],
            'min':  scale(minimum),
            'max':  scale(maximum)}


def get_section_box_frame(view, origin):
    """Returns the section box of a 3D view as a box for the HTML viewer, or None if it is not active."""
    if not view.IsSectionBoxActive:
        return None
    box = view.GetSectionBox()
    t   = box.Transform
    return _frame(t.Origin, [t.BasisX, t.BasisY, t.BasisZ], _vector(box.Min), _vector(box.Max), origin)


def get_view_cut(view, origin):
    """Returns the data that the HTML viewer needs to reproduce a view.

    Args:
        view (View): A view accepted by can_cut_model().
        origin (XYZ): MeshExportContext.origin

    Returns:
        dict: name, type, box and, for 3D views, camera direction.
    """
    data = {'name': view.Name, 'type': str(view.ViewType)}

    if view.ViewType == ViewType.ThreeD:
        data['box']    = get_section_box_frame(view, origin)
        data['camera'] = get_camera(view, origin)
        return data

    # The box is expressed in the directions of the view: right, up and towards the viewer
    axes = [view.RightDirection, view.UpDirection, view.ViewDirection]
    crop = view.CropBox
    t    = crop.Transform
    minimum, maximum = [None] * 3, [None] * 3

    corners = [t.OfPoint(XYZ(x, y, z)) - t.Origin for x in (crop.Min.X, crop.Max.X)
                                                  for y in (crop.Min.Y, crop.Max.Y)
                                                  for z in (crop.Min.Z, crop.Max.Z)]
    if view.CropBoxActive:
        for i in (0, 1):
            values     = [c.DotProduct(axes[i]) for c in corners]
            minimum[i] = min(values)
            maximum[i] = max(values)

    if isinstance(view, ViewPlan):
        cut   = get_plan_plane_elevation(view, PlanViewPlane.CutPlane)
        depth = get_plan_plane_elevation(view, PlanViewPlane.ViewDepthPlane)
        if cut is not None:
            maximum[2] = cut - t.Origin.Z
        if depth is not None:
            minimum[2] = depth - t.Origin.Z - PLAN_EXTRA_DEPTH
    else:
        maximum[2] = (view.Origin - t.Origin).DotProduct(axes[2])
        far_clip   = view.get_Parameter(BuiltInParameter.VIEWER_BOUND_FAR_CLIPPING)
        if far_clip is None or far_clip.AsInteger() != 0:  # 0 = No clip
            minimum[2] = min(c.DotProduct(axes[2]) for c in corners)

    data['box'] = _frame(t.Origin, axes, minimum, maximum, origin)
    return data


def get_camera(view, origin):
    """Returns the camera of a 3D view in the coordinates of the HTML viewer."""
    orientation = view.GetOrientation()
    return {'eye':         [v * FEET_TO_METERS for v in _vector(orientation.EyePosition - origin)],
            'forward':     _vector(orientation.ForwardDirection),
            'up':          _vector(orientation.UpDirection),
            'perspective': bool(view.IsPerspective)}


def get_length_unit(doc):
    """Returns the unit used to show the measurements: 'mm', 'm' or 'ft'."""
    unit = doc.GetUnits().GetFormatOptions(SpecTypeId.Length).GetUnitTypeId().TypeId.lower()
    if 'feet' in unit or 'inch' in unit:
        return 'ft'
    return 'mm' if 'millimeters' in unit else 'm'


def to_bytes(values, value_type):
    """Converts a .NET list of 4-byte numbers (Single or Int32) into a byte array."""
    size   = values.Count * 4
    result = Array.CreateInstance(Byte, size)
    Buffer.BlockCopy(values.ToArray(), 0, result, 0, size)
    return result


def compress(data):
    """Returns the byte array compressed with gzip."""
    stream = MemoryStream()
    gzip   = GZipStream(stream, CompressionMode.Compress, True)
    gzip.Write(data, 0, data.Length)
    gzip.Close()
    return stream.ToArray()


def write_html_viewer(template_path, html_path, info, buffers):
    """Writes a standalone HTML file: the viewer template plus the compressed model.

    Args:
        template_path (str): Path of the viewer template.
        html_path (str): Path of the file to create.
        info (dict): Serializable data (title, materials, views, camera...).
        buffers (dict): Result of MeshExportContext.get_buffers().
    """
    before, after = File.ReadAllText(template_path, Encoding.UTF8).split(DATA_PLACEHOLDER)

    all_buffers = dict(buffers)
    # ensure_ascii=False: the default fails in IronPython 2.7 when a name has accents or other non-ASCII characters
    all_buffers['info'] = Encoding.UTF8.GetBytes(json.dumps(info, ensure_ascii=False))

    writer = StreamWriter(html_path, False, UTF8Encoding(False))
    try:
        writer.Write(before)
        for name in sorted(all_buffers):
            data = compress(all_buffers[name])
            for start in range(0, data.Length, BASE64_CHUNK):
                count = min(BASE64_CHUNK, data.Length - start)
                writer.Write('<script type="text/plain" data-buffer="{}">'.format(name))
                writer.Write(Convert.ToBase64String(data, start, count))
                writer.Write('</script>\n')
        writer.Write(after)
    finally:
        writer.Close()
