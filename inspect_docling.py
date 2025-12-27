from docling.datamodel.pipeline_options import TableStructureOptions

print("Fields of TableStructureOptions:")
try:
    print(list(TableStructureOptions().model_fields.keys()))
except:
    print(dir(TableStructureOptions()))






