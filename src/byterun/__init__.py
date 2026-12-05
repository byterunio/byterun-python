"""ByteRun: the official Python SDK for the ByteRun platform (https://byterun.io/).

``byterun login`` / ``byterun logout`` are the command line. In code::

    from byterun import ByteRun
    with ByteRun() as client:
        print(client.project().exec("1 + 1").stdout)
"""

from byterun._client import ByteRun, ExecError, ExecResult, Output, Project, UploadResult

__version__ = "0.0.5"

__all__ = ["ByteRun", "Project", "ExecResult", "ExecError", "Output", "UploadResult", "__version__"]
