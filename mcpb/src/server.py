"""Entry point of the jcodemunch-mcp MCPB bundle.

The bundle is the MCPB `uv` server type: the host reads the bundle's
`pyproject.toml`, installs `jcodemunch-mcp` at the version pinned there from
PyPI into an environment it manages, and runs this file. It starts the server
exactly as the `jcodemunch-mcp` command does with no arguments.
"""

import sys


def main():
    try:
        from jcodemunch_mcp.cli_entry import cli
    except ImportError:
        sys.exit(
            "jcodemunch-mcp is not installed in this environment. The bundle's "
            "host installs it from the bundle's pyproject.toml; to run it by "
            "hand, use `uvx jcodemunch-mcp`."
        )
    sys.exit(cli([]))


if __name__ == "__main__":
    main()
