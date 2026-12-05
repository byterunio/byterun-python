"""ByteRun: the official Python SDK for the ByteRun platform (https://byterun.io/).

``byterun login`` / ``byterun logout`` are the command line. In code::

    from byterun import ByteRun
    with ByteRun() as client:
        print(client.project().exec("1 + 1").stdout)
"""

from byterun._client import (
    Allowance, ByteRun, Column, Connection, ExecError, ExecResult, Identity, Output, Project, Schema, SqlResult,
    UploadResult,
)

__version__ = "0.0.6"

__all__ = ["ByteRun", "Project", "ExecResult", "ExecError", "Output", "UploadResult",
           "SqlResult", "Column", "Connection", "Schema", "Identity", "Allowance", "__version__"]
