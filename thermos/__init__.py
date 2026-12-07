"""
THERMOS package.

Usage example:

    from thermos import data_grabber, plotter

    config = {
        "devices": "master",
        "data_dir": "data",
        "output_filename": "thermometers.csv",
        "plot": {
            "out_dir": "data/plots",
            "tz": "Europe/Amsterdam",
            "colors": {"T1": "#1f77b4"},
        },
    }

    downloader = data_grabber.THERMOS(config)
    plotter_inst = plotter.THERMOS(config)

    downloader.download()
    plotter_inst.plot()
"""

from . import data_grabber as data_grabber
from . import plotter as plotter
from . import ble_io as ble_io

__all__ = ["data_grabber", "plotter", "ble_io"]
__version__ = "0.1.0"