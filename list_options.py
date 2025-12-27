import inspect
import docling.datamodel.pipeline_options as options

print("Classes in docling.datamodel.pipeline_options:")
for name, obj in inspect.getmembers(options):
    if inspect.isclass(obj):
        print(name)
