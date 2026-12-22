"""Automated verification flows (docs/flow-api.md): validation, line matching, the runner and reports.

Qt-free; the worker supplies hardware access through runner.FlowHost.
"""

from .report import report_name, summary_lines, write_report
from .runner import Chunk, FlowHost, FlowRunner
from .schema import FORMAT, VERSION, flow_sha256, step_label, validate

__all__ = [
    "FORMAT",
    "VERSION",
    "Chunk",
    "FlowHost",
    "FlowRunner",
    "flow_sha256",
    "report_name",
    "step_label",
    "summary_lines",
    "validate",
    "write_report",
]
