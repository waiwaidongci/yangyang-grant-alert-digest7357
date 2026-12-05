"""Compatibility alias for :mod:`service.domain.merges`.

The merge/split overlay lives in ``merges``; this module re-exports its public
entry points so callers can import either module name.
"""
from .merges import (  # noqa: F401
    configure,
    directory,
    entry_list,
    group_id,
    group_result,
    inbox_items,
    load_groups,
    merge,
    merge_for_entry,
    plan_report,
    read_group,
    split,
)
