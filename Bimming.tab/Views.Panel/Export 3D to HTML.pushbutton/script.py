# -*- coding: utf-8 -*-
__title__   = "Export 3D\nto HTML"
__doc__     = """Exports the active 3D view to a single HTML file that opens in any modern browser, with no internet connection or Revit needed.

In the browser you can:
 - Orbit, pan and zoom
 - Crop the model with a section box (cut elements are shown filled)
 - Cut the model with the plans, sections, elevations and 3D views (with section box) selected during the export
 - Measure with snaps to corners, edges and cut lines

Only what is visible in the 3D view is exported, including links. If its section box is active, only what is inside it.
Not exported: annotations, 2D elements, RPC content (trees, people...), textures and graphic overrides.

Author: Máximo Cubero"""

__min_revit_ver__ = 2021
__max_revit_ver__ = 2026

# CONSTANTS
#==================================================
TEMPLATE_NAME = 'viewer.html'
FOLDER_NAME   = 'HTML 3D Viewer'
PROGRESS_STEP = 50  # Elements between progress bar updates

# IMPORTS
#==================================================
import os
import sys
from Autodesk.Revit.DB import *
from pyrevit import forms, script
from Snippets._bimcore_export import create_report_directory, generate_report_name
from Snippets._bimcore_html_viewer import *
from Snippets._bimcore_strings import sanitize_filename

# VARIABLES
#==================================================
uidoc  = __revit__.ActiveUIDocument
doc    = __revit__.ActiveUIDocument.Document #type:Document
output = script.get_output()

# MAIN
#==================================================
# 1️⃣ CHECK THAT THE ACTIVE VIEW IS VALID
active_view = doc.ActiveView

if not isinstance(active_view, View3D) or active_view.IsTemplate:
    forms.alert('The active view is not a 3D view. Open a 3D view and try again.', exitscript=True)

if not CustomExporter.IsRenderingSupported():
    forms.alert('Revit cannot export 3D geometry on this computer (rendering is not supported).', exitscript=True)

# 2️⃣ SELECT THE VIEWS THAT WILL CUT THE MODEL (OPTIONAL)
selected_views = []
if any(can_cut_model(v) for v in FilteredElementCollector(doc).OfClass(View)):
    selected_views = forms.select_views(title='Views to cut the model in the browser (optional)',
                                        button_name='Continue',
                                        filterfunc=can_cut_model)
    if selected_views is None:  # Window closed. An empty list means that no view is needed
        sys.exit()

# 3️⃣ SELECT WHERE TO SAVE THE FILE
html_path = forms.save_file(files_filter='HTML file (*.html)|*.html',
                            init_dir=create_report_directory(FOLDER_NAME, open_directory=False),
                            default_name=sanitize_filename('{} - {}'.format(doc.Title, active_view.Name)) + '.html',
                            title='Export 3D to HTML')
if not html_path:
    sys.exit()

# 4️⃣ EXPORT THE GEOMETRY
total = max(FilteredElementCollector(doc, active_view.Id).WhereElementIsNotElementType().GetElementCount(), 1)

with forms.ProgressBar(title='Exporting 3D view...', cancellable=True) as pb:

    def update_progress(count):
        if count % PROGRESS_STEP == 0:
            pb.update_progress(min(count, total), total)  # Elements in links are not included in the total
        return pb.cancelled

    context  = MeshExportContext(update_progress)
    exporter = CustomExporter(doc, context)
    exporter.IncludeGeometricObjects = False
    exporter.ShouldStopOnError       = False
    exporter.Export(active_view)

if context.cancelled:
    sys.exit()

if not context.triangle_count:
    if context.errors:
        forms.alert('The geometry could not be read:\n\n{}'.format(context.last_error), exitscript=True)
    forms.alert('There is no 3D geometry visible in the active view.', exitscript=True)

# 5️⃣ GET THE VIEWS
views_data, failed_views = [], []
for view in selected_views:
    try:
        views_data.append(get_view_cut(view, context.origin))
    except Exception as ex:
        failed_views.append((view, ex))

# 6️⃣ WRITE THE FILE
info = {'title':     doc.Title,
        'view':      active_view.Name,
        'date':      generate_report_name('')[1],
        'unit':      get_length_unit(doc),
        'materials': context.materials,
        'camera':    get_camera(active_view, context.origin),
        'box':       get_section_box_frame(active_view, context.origin),
        'views':     views_data}

try:
    write_html_viewer(os.path.join(os.path.dirname(__file__), TEMPLATE_NAME), html_path, info, context.get_buffers())
except Exception as ex:
    forms.alert('The HTML file could not be created:\n\n{}'.format(ex), exitscript=True)

# 7️⃣ REPORT ISSUES AND OPEN THE FILE
if failed_views:
    output.print_md('## Views not included')
    for view, ex in failed_views:
        print('{} {}: {}'.format(output.linkify(view.Id), view.Name, ex))

if context.errors:
    output.print_md('## Geometry not exported')
    print('{} faces could not be read. Last error: {}'.format(context.errors, context.last_error))

os.startfile(html_path)
