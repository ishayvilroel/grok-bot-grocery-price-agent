"""Errors a person running the CLI can act on."""


class IlgpError(Exception):
    """Expected failure. The message is safe to show."""


class ConfigError(IlgpError):
    """The TOML config or environment is inconsistent."""


class DownloadError(IlgpError):
    """A public price file could not be downloaded."""


class MissingFile(DownloadError):
    """The chain's listing did not include this file."""


class ParseError(IlgpError):
    """A downloaded file was not usable XML."""


class BasketError(IlgpError):
    """The basket text could not be read."""
