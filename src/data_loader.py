"""
data_loader.py stub
===================
Stub for the web project. The original data_loader.py in sign-lan
requires HDF5 files and the full ISL-DATA directory, which are not
present on the web server.

The isl500_service.py service only needs preprocessing and the GRU
model — it does NOT use load_h5_file or load_mapping.
"""

def load_h5_file(*args, **kwargs):
    raise NotImplementedError(
        "load_h5_file is not available in the web project. "
        "It requires the original ISL-DATA HDF5 dataset."
    )

def load_mapping(*args, **kwargs):
    raise NotImplementedError(
        "load_mapping is not available in the web project. "
        "It requires the original ISL-DATA mapping CSV files."
    )

def get_label_from_path(*args, **kwargs):
    raise NotImplementedError("get_label_from_path not available in web project.")
