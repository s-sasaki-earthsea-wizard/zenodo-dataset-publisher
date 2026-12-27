# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Package research datasets reproducibly and publish them on Zenodo."""

__version__ = "0.1.0"


class DatasetError(RuntimeError):
    """The package cannot be built, or a check before an upload failed."""
