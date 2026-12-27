from __future__ import annotations

from io import BytesIO
from datetime import datetime
from math import ceil, floor
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import Flowable, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


st.set_page_config(page_title="Axle Process Monitor", page_icon="⚙️", layout="wide")

SPEC_LSL = 130.043
SPEC_USL = 130.068
SUBGROUP_SIZE = 5
XBAR_A2 = 0.577
R_D3 = 0.0
R_D4 = 2.114
SUBGROUP_D2 = 2.326

st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&family=DM+Sans:wght@400;500;600;700&display=swap');
    :root {
        --ink: #162522;
        --muted: #65736f;
        --paper: #f4f6f2;
        --line: #dce3dc;
        --green: #146b52;
        --orange: #b84f24;
    }
    html, body, [class*="st-"] { font-family: 'DM Sans', sans-serif; }
    .stApp { background: var(--paper); color: var(--ink); }
    .block-container { padding-top: 2.2rem; max-width: 1440px; }
    h1, h2, h3 { color: var(--ink); letter-spacing: 0; }
    h1 { font-size: 2.15rem; font-weight: 700; }
    [data-testid="stMetric"] {
        background: #fff; border: 1px solid var(--line); border-radius: 6px;
        padding: 16px 18px;
    }
    [data-testid="stMetricLabel"] { color: var(--muted); }
    [data-testid="stMetricValue"] { color: var(--ink); }
    .eyebrow { color: var(--green); font: 500 0.76rem 'DM Mono', monospace;
        letter-spacing: 0; text-transform: uppercase; }
    .status-box { border-left: 4px solid var(--green); background: #e8f1ec;
        padding: 14px 18px; border-radius: 0 5px 5px 0; margin: 0.5rem 0 1.25rem; }
    .status-box.alert { border-left-color: var(--orange); background: #f8ece5; }
    .status-title { font-weight: 700; margin-bottom: 3px; }
    .status-copy { color: #000000; }
    .date-time { color: var(--muted); font: 500 0.82rem 'DM Mono', monospace;
        text-align: right; padding-top: 0.65rem; line-height: 1.5; }
    [data-testid="stDownloadButton"] button {
        background: var(--green) !important;
        border: 1px solid var(--green) !important;
        color: #ffffff !important;
    }
    [data-testid="stDownloadButton"] button * { color: #ffffff !important; }
    [data-testid="stDownloadButton"] button:hover { background: #0f5943 !important; }
    </style>
    """,
    unsafe_allow_html=True,
)


def find_trend(values: pd.Series, run_length: int = 7) -> set[int]:
    """Return row positions belonging to a run of consecutive rises or falls."""
    trend_positions: set[int] = set()
    numbers = values.tolist()
    for start in range(len(numbers) - run_length + 1):
        window = numbers[start : start + run_length]
        if all(left < right for left, right in zip(window, window[1:])) or all(
            left > right for left, right in zip(window, window[1:])
        ):
            trend_positions.update(range(start, start + run_length))
    return trend_positions


def find_western_electric_signals(values: pd.Series, center: float, sigma: float) -> dict[str, set[int]]:
    """Return point positions matching the four Western Electric X-bar rules."""
    rules = {
        "Beyond 3 sigma": set(),
        "2 of 3 beyond 2 sigma": set(),
        "4 of 5 beyond 1 sigma": set(),
        "8 on one side": set(),
    }
    if not sigma or pd.isna(sigma):
        return rules

    z_scores = [(float(value) - center) / sigma for value in values]
    rules["Beyond 3 sigma"].update(
        index for index, score in enumerate(z_scores) if abs(score) > 3
    )
    for start in range(len(z_scores) - 2):
        window = z_scores[start : start + 3]
        for side in (1, -1):
            matches = [index for index, score in enumerate(window) if side * score > 2]
            if len(matches) >= 2:
                rules["2 of 3 beyond 2 sigma"].update(start + index for index in matches)
    for start in range(len(z_scores) - 4):
        window = z_scores[start : start + 5]
        for side in (1, -1):
            matches = [index for index, score in enumerate(window) if side * score > 1]
            if len(matches) >= 4:
                rules["4 of 5 beyond 1 sigma"].update(start + index for index in matches)
    for start in range(len(z_scores) - 7):
        window = z_scores[start : start + 8]
        if all(score > 0 for score in window) or all(score < 0 for score in window):
            rules["8 on one side"].update(range(start, start + 8))
    return rules


def make_subgroups(frame: pd.DataFrame, measurement: str) -> pd.DataFrame:
    """Summarize consecutive full groups for one measurement side."""
    subgroup_rows = []
    for start in range(0, len(frame) - SUBGROUP_SIZE + 1, SUBGROUP_SIZE):
        subgroup = frame.iloc[start : start + SUBGROUP_SIZE]
        values = subgroup[measurement]
        subgroup_rows.append({
            "_subgroup_label": f"{subgroup['_serial_label'].iloc[0]} - {subgroup['_serial_label'].iloc[-1]}",
            "_xbar": float(values.mean()),
            "_range": float(values.max() - values.min()),
        })
    return pd.DataFrame(subgroup_rows, columns=["_subgroup_label", "_xbar", "_range"])


def make_chart(
    frame: pd.DataFrame,
    measurement: str,
    mean: float,
    stddev: float,
    outlier_positions: set[int],
    trend_positions: set[int],
    axis_min: float,
    axis_max: float,
    axis_dtick: float,
    order_description: str = "upload order",
) -> go.Figure:
    values = frame[measurement]
    x_values = frame["_serial_label"]
    spec_positions = set(frame.index[(values < SPEC_LSL) | (values > SPEC_USL)])
    outlier_mask = [position in outlier_positions and position not in spec_positions for position in range(len(frame))]
    spec_mask = [position in spec_positions for position in range(len(frame))]
    trend_mask = [
        position in trend_positions and position not in outlier_positions and position not in spec_positions
        for position in range(len(frame))
    ]
    regular_mask = [
        position not in outlier_positions and position not in trend_positions and position not in spec_positions
        for position in range(len(frame))
    ]
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=x_values,
            y=values,
            mode="lines",
            line={"color": "#b9c7c0", "width": 1.5},
            hoverinfo="skip",
            showlegend=False,
        )
    )
    for mask, name, color, symbol, size in (
        (regular_mask, "Within limits", "#146b52", "circle", 8),
        (trend_mask, "Trend", "#d58a20", "diamond", 10),
        (outlier_mask, "Beyond 3σ", "#b84f24", "x", 12),
        (spec_mask, "Outside specification", "#c62828", "x", 13),
    ):
        indices = [position for position, include in enumerate(mask) if include]
        if indices:
            figure.add_trace(
                go.Scatter(
                    x=x_values.iloc[indices],
                    y=values.iloc[indices],
                    mode="markers",
                    name=name,
                    marker={"color": color, "symbol": symbol, "size": size},
                    customdata=frame["_serial_label"].iloc[indices],
                    hovertemplate="Serial: %{customdata}<br>" + measurement + ": %{y}<extra></extra>",
                )
            )

    for value, label, color, dash, width in (
        (mean, "Mean", "#162522", "solid", 2),
        (mean + stddev, "+1σ", "#78a89a", "dot", 1),
        (mean - stddev, "-1σ", "#78a89a", "dot", 1),
        (mean + 2 * stddev, "+2σ", "#d58a20", "dashdot", 1),
        (mean - 2 * stddev, "-2σ", "#d58a20", "dashdot", 1),
        (mean + 3 * stddev, "+3σ", "#b84f24", "dash", 1.5),
        (mean - 3 * stddev, "-3σ", "#b84f24", "dash", 1.5),
        (SPEC_USL, "USL", "#496da8", "solid", 1.5),
        (SPEC_LSL, "LSL", "#496da8", "solid", 1.5),
    ):
        figure.add_hline(
            y=value,
            line_color=color,
            line_dash=dash,
            line_width=width,
            annotation_text=f"{label} ({value:.3f})",
            annotation_position="right",
            annotation_font_color="#000000",
        )

    figure.update_layout(
        height=390,
        margin={"l": 12, "r": 110, "t": 26, "b": 10},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="#ffffff",
        font={"family": "DM Sans, sans-serif", "color": "#000000", "size": 12},
        legend={"orientation": "h", "y": 1.08, "x": 0, "font": {"color": "#000000"}},
        xaxis={
            "title": {"text": f"Serial number ({order_description})", "font": {"color": "#000000"}},
            "type": "category",
            "showgrid": False,
            "showline": True,
            "linecolor": "#000000",
            "linewidth": 1.5,
            "ticks": "outside",
            "tickcolor": "#000000",
            "ticklen": 5,
            "tickfont": {"color": "#000000"},
        },
        yaxis={
            "title": {"text": measurement.title(), "font": {"color": "#000000"}},
            "showline": True,
            "linecolor": "#000000",
            "linewidth": 1.5,
            "ticks": "outside",
            "tickcolor": "#000000",
            "ticklen": 5,
            "tickfont": {"color": "#000000"},
            "gridcolor": "#000000",
            "gridwidth": 0.6,
            "zeroline": True,
            "zerolinecolor": "#000000",
            "zerolinewidth": 1,
            "range": [axis_min, axis_max],
            "dtick": axis_dtick,
        },
        hovermode="closest",
    )
    return figure


def make_subgroup_chart(
    frame: pd.DataFrame,
    value_column: str,
    title: str,
    center: float,
    lower_limit: float,
    upper_limit: float,
    signal_positions: set[int],
    sigma: float | None = None,
    order_description: str = "upload order",
) -> go.Figure:
    values = frame[value_column]
    x_values = frame["_subgroup_label"]
    figure = go.Figure()
    figure.add_trace(go.Scatter(
        x=x_values,
        y=values,
        mode="lines",
        line={"color": "#b9c7c0", "width": 1.5},
        hoverinfo="skip",
        showlegend=False,
    ))
    regular_positions = [position for position in range(len(frame)) if position not in signal_positions]
    if regular_positions:
        figure.add_trace(go.Scatter(
            x=x_values.iloc[regular_positions],
            y=values.iloc[regular_positions],
            mode="markers",
            name="No signal",
            marker={"color": "#146b52", "symbol": "circle", "size": 8},
            customdata=x_values.iloc[regular_positions],
            hovertemplate="Serial: %{customdata}<br>" + title + ": %{y:.5f}<extra></extra>",
        ))
    if signal_positions:
        positions = sorted(signal_positions)
        figure.add_trace(go.Scatter(
            x=x_values.iloc[positions],
            y=values.iloc[positions],
            mode="markers",
            name="Western Electric signal" if sigma is not None else "Outside control limits",
            marker={"color": "#c62828", "symbol": "x", "size": 12, "line": {"width": 2}},
            customdata=x_values.iloc[positions],
            hovertemplate="Serial: %{customdata}<br>" + title + ": %{y:.5f}<extra></extra>",
        ))

    lines = [
        (center, "Center line", "#162522", "solid", 2),
        (upper_limit, "UCL", "#b84f24", "dash", 1.5),
        (lower_limit, "LCL", "#b84f24", "dash", 1.5),
    ]
    if sigma is not None and sigma > 0:
        lines.extend([
            (center + sigma, "+1σ", "#78a89a", "dot", 1),
            (center - sigma, "-1σ", "#78a89a", "dot", 1),
            (center + 2 * sigma, "+2σ", "#d58a20", "dashdot", 1),
            (center - 2 * sigma, "-2σ", "#d58a20", "dashdot", 1),
        ])
    for value, label, color, dash, width in lines:
        figure.add_hline(
            y=value,
            line_color=color,
            line_dash=dash,
            line_width=width,
            annotation_text=f"{label} ({value:.5f})",
            annotation_position="right",
            annotation_font_color="#000000",
        )

    axis_values = [float(values.min()), float(values.max()), lower_limit, upper_limit]
    axis_min = min(axis_values)
    axis_max = max(axis_values)
    padding = (axis_max - axis_min) * 0.08 if axis_max > axis_min else max(abs(axis_max) * 0.05, 0.1)
    figure.update_layout(
        height=350,
        margin={"l": 12, "r": 110, "t": 26, "b": 10},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="#ffffff",
        font={"family": "DM Sans, sans-serif", "color": "#000000", "size": 12},
        legend={"orientation": "h", "y": 1.08, "x": 0, "font": {"color": "#000000"}},
        xaxis={
            "title": {"text": f"Serial number ({order_description})", "font": {"color": "#000000"}},
            "type": "category",
            "showgrid": False,
            "tickfont": {"color": "#000000"},
        },
        yaxis={
            "title": {"text": title, "font": {"color": "#000000"}},
            "showline": True,
            "linecolor": "#000000",
            "ticks": "outside",
            "tickcolor": "#000000",
            "tickfont": {"color": "#000000"},
            "gridcolor": "#dce3dc",
            "range": [axis_min - padding, axis_max + padding],
        },
        hovermode="closest",
    )
    return figure


class PdfControlChart(Flowable):
    def __init__(
        self,
        frame: pd.DataFrame,
        measurement: str,
        result: dict[str, object],
        axis_min: float,
        axis_max: float,
        order_description: str,
    ):
        super().__init__()
        self.frame = frame
        self.measurement = measurement
        self.result = result
        self.axis_min = axis_min
        self.axis_max = axis_max
        self.order_description = order_description
        self.height = 2.45 * inch

    def wrap(self, avail_width: float, avail_height: float) -> tuple[float, float]:
        self.width = avail_width
        return self.width, self.height

    def draw(self) -> None:
        canvas = self.canv
        plot_left, plot_bottom = 32, 29
        plot_width = self.width - plot_left - 8
        plot_height = self.height - 42 - plot_bottom
        canvas.saveState()
        canvas.setFillColor(colors.white)
        canvas.rect(plot_left, plot_bottom, plot_width, plot_height, fill=1, stroke=0)

        for tick in range(5):
            value = self.axis_min + (self.axis_max - self.axis_min) * tick / 4
            y = plot_bottom + plot_height * tick / 4
            canvas.setStrokeColor(colors.HexColor("#dce3dc"))
            canvas.setLineWidth(0.5)
            canvas.line(plot_left, y, plot_left + plot_width, y)
            canvas.setFillColor(colors.HexColor("#43514d"))
            canvas.setFont("Helvetica", 7)
            canvas.drawRightString(plot_left - 5, y - 2, f"{value:.3f}")

        def y_position(value: float) -> float:
            return plot_bottom + (value - self.axis_min) / (self.axis_max - self.axis_min) * plot_height

        for value, color, dash in (
            (float(self.result["mean"]) - 3 * float(self.result["stddev"]), "#b84f24", [5, 2]),
            (float(self.result["mean"]) - 2 * float(self.result["stddev"]), "#d58a20", [3, 2]),
            (float(self.result["mean"]) - float(self.result["stddev"]), "#78a89a", [1, 2]),
            (float(self.result["mean"]), "#162522", []),
            (float(self.result["mean"]) + float(self.result["stddev"]), "#78a89a", [1, 2]),
            (float(self.result["mean"]) + 2 * float(self.result["stddev"]), "#d58a20", [3, 2]),
            (float(self.result["mean"]) + 3 * float(self.result["stddev"]), "#b84f24", [5, 2]),
            (SPEC_LSL, "#496da8", [1, 2]),
            (SPEC_USL, "#496da8", [1, 2]),
        ):
            y = y_position(value)
            canvas.setStrokeColor(colors.HexColor(color))
            canvas.setDash(dash)
            canvas.setLineWidth(1)
            canvas.line(plot_left, y, plot_left + plot_width, y)
            canvas.setDash()

        values = self.frame[self.measurement].tolist()
        positions = [
            (plot_left + plot_width * index / max(len(values) - 1, 1), y_position(value))
            for index, value in enumerate(values)
        ]
        canvas.setStrokeColor(colors.HexColor("#aab9b2"))
        canvas.setLineWidth(0.8)
        for start, end in zip(positions, positions[1:]):
            canvas.line(start[0], start[1], end[0], end[1])

        marker_legend_y = self.height - 10
        for legend_x, label, color, marker in (
            (plot_left, "In control", "#146b52", "circle"),
            (plot_left + 78, "Trend", "#d58a20", "circle"),
            (plot_left + 128, "Beyond 3 sigma", "#b84f24", "cross"),
        ):
            canvas.setStrokeColor(colors.HexColor(color))
            canvas.setFillColor(colors.HexColor(color))
            if marker == "cross":
                canvas.line(legend_x - 3, marker_legend_y - 3, legend_x + 3, marker_legend_y + 3)
                canvas.line(legend_x - 3, marker_legend_y + 3, legend_x + 3, marker_legend_y - 3)
            else:
                canvas.circle(legend_x, marker_legend_y, 2.5, fill=1, stroke=0)
            canvas.setFillColor(colors.HexColor("#43514d"))
            canvas.setFont("Helvetica", 7)
            canvas.drawString(legend_x + 6, marker_legend_y - 2, label)

        line_legend_y = self.height - 23
        for legend_x, label, color, dash in (
            (plot_left, "Mean", "#162522", []),
            (plot_left + 46, "+/-1 sigma", "#78a89a", [1, 2]),
            (plot_left + 102, "+/-2 sigma", "#d58a20", [3, 2]),
            (plot_left + 158, "+/-3 sigma", "#b84f24", [5, 2]),
        ):
            canvas.setStrokeColor(colors.HexColor(color))
            canvas.setDash(dash)
            canvas.line(legend_x, line_legend_y, legend_x + 10, line_legend_y)
            canvas.setDash()
            canvas.setFillColor(colors.HexColor("#43514d"))
            canvas.setFont("Helvetica", 7)
            canvas.drawString(legend_x + 14, line_legend_y - 2, label)

        canvas.setStrokeColor(colors.HexColor("#496da8"))
        canvas.setDash([1, 2])
        canvas.line(plot_left, line_legend_y - 11, plot_left + 10, line_legend_y - 11)
        canvas.setDash()
        canvas.setFillColor(colors.HexColor("#43514d"))
        canvas.setFont("Helvetica", 7)
        canvas.drawString(plot_left + 14, line_legend_y - 13, f"LSL {SPEC_LSL:.3f} / USL {SPEC_USL:.3f}")

        outliers = self.result["outliers"]
        trends = self.result["trends"]
        for index, (x, y) in enumerate(positions):
            if index in outliers:
                canvas.setStrokeColor(colors.HexColor("#b84f24"))
                canvas.line(x - 3, y - 3, x + 3, y + 3)
                canvas.line(x - 3, y + 3, x + 3, y - 3)
            else:
                canvas.setFillColor(colors.HexColor("#d58a20" if index in trends else "#146b52"))
                canvas.circle(x, y, 2.5, fill=1, stroke=0)

        canvas.setFillColor(colors.HexColor("#43514d"))
        canvas.setFont("Helvetica", 7)
        serials = self.frame["_serial_label"].tolist()
        for index in sorted({0, len(serials) - 1}):
            x = positions[index][0]
            label = str(serials[index])[:24]
            if index == 0:
                canvas.drawString(x, plot_bottom - 12, label)
            elif index == len(serials) - 1:
                canvas.drawRightString(x, plot_bottom - 12, label)
            else:
                canvas.drawCentredString(x, plot_bottom - 12, label)
        canvas.setFont("Helvetica", 7)
        canvas.drawCentredString(
            plot_left + plot_width / 2, 4, f"Serial number ({self.order_description})"
        )
        canvas.restoreState()


class PdfSubgroupChart(Flowable):
    def __init__(
        self,
        frame: pd.DataFrame,
        value_column: str,
        title: str,
        center: float,
        lower_limit: float,
        upper_limit: float,
        signal_positions: set[int],
        sigma: float | None = None,
        order_description: str = "upload order",
    ):
        super().__init__()
        self.frame = frame
        self.value_column = value_column
        self.title = title
        self.center = center
        self.lower_limit = lower_limit
        self.upper_limit = upper_limit
        self.signal_positions = signal_positions
        self.sigma = sigma
        self.order_description = order_description
        self.height = 2.0 * inch

    def wrap(self, avail_width: float, avail_height: float) -> tuple[float, float]:
        self.width = avail_width
        return self.width, self.height

    def draw(self) -> None:
        canvas = self.canv
        values = [float(value) for value in self.frame[self.value_column]]
        observed_min = min(values + [self.lower_limit, self.center])
        observed_max = max(values + [self.upper_limit, self.center])
        padding = (observed_max - observed_min) * 0.08
        if padding == 0:
            padding = max(abs(observed_max) * 0.001, 0.001)
        axis_min = observed_min - padding
        axis_max = observed_max + padding
        plot_left, plot_bottom = 31, 25
        plot_right, plot_top = self.width - 39, self.height - 18
        plot_width = plot_right - plot_left
        plot_height = plot_top - plot_bottom

        def y_position(value: float) -> float:
            return plot_bottom + (value - axis_min) / (axis_max - axis_min) * plot_height

        canvas.saveState()
        canvas.setFillColor(colors.white)
        canvas.rect(plot_left, plot_bottom, plot_width, plot_height, fill=1, stroke=0)

        for tick in range(3):
            value = axis_min + (axis_max - axis_min) * tick / 2
            y = y_position(value)
            canvas.setStrokeColor(colors.HexColor("#dce3dc"))
            canvas.setLineWidth(0.45)
            canvas.line(plot_left, y, plot_right, y)
            canvas.setFillColor(colors.HexColor("#43514d"))
            canvas.setFont("Helvetica", 6)
            canvas.drawRightString(plot_left - 4, y - 2, f"{value:.4f}")

        control_lines = [
            (self.upper_limit, "UCL", "#b84f24", [4, 2]),
            (self.center, "CL", "#162522", []),
            (self.lower_limit, "LCL", "#b84f24", [4, 2]),
        ]
        if self.sigma is not None and self.sigma > 0:
            control_lines.extend([
                (self.center + self.sigma, "+1 sigma", "#78a89a", [1, 2]),
                (self.center - self.sigma, "-1 sigma", "#78a89a", [1, 2]),
                (self.center + 2 * self.sigma, "+2 sigma", "#d58a20", [3, 2]),
                (self.center - 2 * self.sigma, "-2 sigma", "#d58a20", [3, 2]),
            ])
        for value, _, color, dash in control_lines:
            y = y_position(value)
            canvas.setStrokeColor(colors.HexColor(color))
            canvas.setDash(dash)
            canvas.setLineWidth(0.8)
            canvas.line(plot_left, y, plot_right, y)
        canvas.setDash()

        positions = [
            (
                plot_left + plot_width * index / max(len(values) - 1, 1),
                y_position(value),
            )
            for index, value in enumerate(values)
        ]
        canvas.setStrokeColor(colors.HexColor("#aab9b2"))
        canvas.setLineWidth(0.8)
        for start, end in zip(positions, positions[1:]):
            canvas.line(start[0], start[1], end[0], end[1])

        for index, (x, y) in enumerate(positions):
            if index in self.signal_positions:
                canvas.setStrokeColor(colors.HexColor("#c62828"))
                canvas.setLineWidth(1.4)
                canvas.line(x - 3, y - 3, x + 3, y + 3)
                canvas.line(x - 3, y + 3, x + 3, y - 3)
            else:
                canvas.setFillColor(colors.HexColor("#146b52"))
                canvas.circle(x, y, 2.3, fill=1, stroke=0)

        canvas.setFillColor(colors.HexColor("#43514d"))
        canvas.setFont("Helvetica", 6)
        for index in sorted({0, len(values) // 2, len(values) - 1}):
            x = positions[index][0]
            label = str(self.frame["_subgroup_label"].iloc[index])[:16]
            canvas.drawCentredString(x, plot_bottom - 9, label)

        canvas.setFont("Helvetica-Bold", 7)
        canvas.setFillColor(colors.HexColor("#162522"))
        canvas.drawString(plot_left, self.height - 10, self.title)
        canvas.setFont("Helvetica", 6)
        for value, label, color, _ in control_lines[:3]:
            canvas.setFillColor(colors.HexColor(color))
            canvas.drawString(plot_right + 3, y_position(value) - 2, label)
        canvas.setFillColor(colors.HexColor("#43514d"))
        canvas.drawCentredString(
            plot_left + plot_width / 2, 4, f"Subgroup ({self.order_description})"
        )
        canvas.restoreState()


def build_pdf_report(
    frame: pd.DataFrame,
    analysis: dict[str, dict[str, object]],
    statistics: dict[str, dict[str, float]],
    subgroup_frames: dict[str, pd.DataFrame],
    subgroup_analysis: dict[str, dict[str, object]],
    outlier_count: int,
    trend_sides: list[str],
    axis_min: float,
    axis_max: float,
    source_name: str,
    sheet_name: str,
    generated_at: datetime,
    order_description: str,
) -> bytes:
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=0.55 * inch,
        leftMargin=0.55 * inch,
        topMargin=0.55 * inch,
        bottomMargin=0.6 * inch,
        title="Axle Grinding Process Report",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ReportTitle", parent=styles["Title"], textColor=colors.HexColor("#162522"), alignment=0))
    styles.add(ParagraphStyle(name="Section", parent=styles["Heading2"], textColor=colors.HexColor("#146b52"), spaceBefore=10, spaceAfter=5))
    styles.add(ParagraphStyle(name="Small", parent=styles["BodyText"], fontSize=8, leading=10))
    story: list[Flowable] = [
        Paragraph("Grinding Machine Performance Monitor", styles["ReportTitle"]),
        Paragraph(
            f"Generated {generated_at:%d %b %Y, %H:%M:%S} IST &nbsp; | &nbsp; "
            f"Workbook: {escape(source_name)} &nbsp; | &nbsp; Worksheet: {escape(sheet_name)}",
            styles["Small"],
        ),
        Spacer(1, 10),
        Paragraph("Process summary", styles["Section"]),
    ]

    summary_table = Table(
        [
            ["Left measurement", "Right measurement", "Valid measurements"],
            [f"{statistics['left']['mean']:.3f}", f"{statistics['right']['mean']:.3f}", f"{len(frame):,}"],
            [
                f"Sample std. dev.: {statistics['left']['stddev']:.3f}",
                f"Sample std. dev.: {statistics['right']['stddev']:.3f}",
                "",
            ],
        ],
        colWidths=[2.4 * inch] * 3,
    )
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8f1ec")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#43514d")),
        ("TEXTCOLOR", (0, 1), (-1, 1), colors.HexColor("#162522")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#dce3dc")),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#dce3dc")),
    ]))
    story.append(summary_table)

    if outlier_count:
        recommendation = (
            f"<b>STOP MACHINE: {outlier_count} point(s) beyond 3 sigma.</b> "
            "Stop the machine and hand over to maintenance for inspection before resuming production."
        )
    elif trend_sides:
        sides = " and ".join(side.title() for side in trend_sides)
        recommendation = (
            f"<b>Possible process trend: {escape(sides)}.</b> "
            "Check setup, tooling, and measurement conditions; inform the process owner and monitor the next measurements closely."
        )
    else:
        recommendation = (
            "<b>No 3 sigma outliers or sustained trend detected.</b> "
            "Continue normal operation and routine monitoring."
        )
    recommendation_table = Table([[Paragraph(recommendation, styles["BodyText"])]], colWidths=[7.2 * inch])
    recommendation_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8ece5" if outlier_count or trend_sides else "#e8f1ec")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#b84f24" if outlier_count or trend_sides else "#146b52")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.extend([Spacer(1, 9), recommendation_table])

    chart_headings = []
    chart_summaries = []
    charts = []
    findings = []
    for measurement in ("left", "right"):
        result = analysis[measurement]
        chart_headings.append(Paragraph(f"{measurement.title()} measurement", styles["Heading3"]))
        chart_summaries.append(Paragraph(
            f"Mean: {float(result['mean']):.3f} &nbsp; | &nbsp; "
            f"Sample std. dev.: {float(result['stddev']):.3f}<br/>"
            f"3 sigma limits: {float(result['lower_limit']):.3f} to {float(result['upper_limit']):.3f}",
            styles["Small"],
        ))
        charts.append(
            PdfControlChart(frame, measurement, result, axis_min, axis_max, order_description)
        )
        if result["outliers"]:
            labels = ", ".join(str(value) for value in frame.loc[sorted(result["outliers"]), "_serial_label"])
            finding = f"Beyond 3 sigma: serial number(s) {labels}. Stop machine and hand over for maintenance."
        elif result["trends"]:
            finding = "A run of 7 consecutive increases or decreases was detected. Check for process drift and monitor closely."
        else:
            finding = "No outliers or sustained trend detected for this measurement."
        findings.append(Paragraph(escape(finding), styles["Small"]))

    chart_table = Table(
        [chart_headings, chart_summaries, charts, findings],
        colWidths=[3.6 * inch, 3.6 * inch],
    )
    chart_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBEFORE", (1, 0), (1, -1), 0.5, colors.HexColor("#dce3dc")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([Paragraph("Control charts", styles["Section"]), chart_table])

    story.extend([
        Paragraph("X-bar and R control charts", styles["Section"]),
        Paragraph(
            f"Each subgroup contains {SUBGROUP_SIZE} consecutive valid measurements in "
            f"{escape(order_description)}. "
            f"There are {len(subgroup_frames['left'])} complete subgroups; "
            f"{len(frame) % SUBGROUP_SIZE} trailing measurement(s) are excluded.",
            styles["Small"],
        ),
    ])
    if len(subgroup_frames["left"]) < 2:
        story.append(Paragraph(
            "At least two complete subgroups are required to estimate control limits. "
            "The X-bar/R plots and calculated limits are therefore unavailable for this upload.",
            styles["Small"],
        ))
    else:
        for measurement in ("left", "right"):
            subgroup_frame = subgroup_frames[measurement]
            result = subgroup_analysis[measurement]
            story.append(Paragraph(f"{measurement.title()} measurement", styles["Heading3"]))
            xbar_chart = PdfSubgroupChart(
                subgroup_frame,
                "_xbar",
                "X-bar chart",
                float(result["xbar_center"]),
                float(result["xbar_lower"]),
                float(result["xbar_upper"]),
                result["xbar_signal_positions"],
                float(result["xbar_sigma"]),
                order_description=order_description,
            )
            range_chart = PdfSubgroupChart(
                subgroup_frame,
                "_range",
                "R chart",
                float(result["range_center"]),
                float(result["range_lower"]),
                float(result["range_upper"]),
                result["range_signal_positions"],
                order_description=order_description,
            )
            subgroup_chart_table = Table(
                [[xbar_chart, range_chart]],
                colWidths=[3.6 * inch, 3.6 * inch],
            )
            subgroup_chart_table.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBEFORE", (1, 0), (1, -1), 0.5, colors.HexColor("#dce3dc")),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]))
            story.append(subgroup_chart_table)

            if result["range_center"] == 0:
                xbar_finding = (
                    "All subgroup ranges are zero; variation and X-bar sigma zones are degenerate. "
                    "Verify the measurements and measurement system before interpreting stability."
                )
            elif result["xbar_signal_positions"]:
                detected_rules = [
                    name for name, positions in result["xbar_rule_signals"].items() if positions
                ]
                xbar_finding = "Western Electric signal(s): " + "; ".join(detected_rules) + "."
            else:
                xbar_finding = "No Western Electric X-bar signals detected."
            if result["range_signal_positions"]:
                range_labels = ", ".join(
                    subgroup_frame.loc[
                        sorted(result["range_signal_positions"]), "_subgroup_label"
                    ].tolist()
                )
                range_finding = f"R-chart signal(s) outside limits: {range_labels}."
            else:
                range_finding = "All subgroup ranges are within R-chart limits."
            story.append(Paragraph(
                escape(f"{xbar_finding} {range_finding}"),
                styles["Small"],
            ))

        parameter_rows = [
            ["Calculated limit / estimate", "Left", "Right"],
            ["X-bar center line", *[
                f"{float(subgroup_analysis[side]['xbar_center']):.5f}"
                for side in ("left", "right")
            ]],
            ["X-bar LCL / UCL", *[
                f"{float(subgroup_analysis[side]['xbar_lower']):.5f} / "
                f"{float(subgroup_analysis[side]['xbar_upper']):.5f}"
                for side in ("left", "right")
            ]],
            ["X-bar sigma estimate", *[
                f"{float(subgroup_analysis[side]['xbar_sigma']):.5f}"
                for side in ("left", "right")
            ]],
            ["R center line", *[
                f"{float(subgroup_analysis[side]['range_center']):.5f}"
                for side in ("left", "right")
            ]],
            ["R LCL / UCL", *[
                f"{float(subgroup_analysis[side]['range_lower']):.5f} / "
                f"{float(subgroup_analysis[side]['range_upper']):.5f}"
                for side in ("left", "right")
            ]],
        ]
        parameter_table = Table(
            parameter_rows,
            colWidths=[2.55 * inch, 2.32 * inch, 2.32 * inch],
        )
        parameter_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8f1ec")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#dce3dc")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([Spacer(1, 5), parameter_table])

    story.extend([
        Paragraph("Parameters and equations", styles["Heading3"]),
        Paragraph(
            f"n = {SUBGROUP_SIZE} measurements per subgroup; "
            f"m = {len(subgroup_frames['left'])} complete subgroups; "
            f"A2 = {XBAR_A2:.3f}, D3 = {R_D3:.3f}, D4 = {R_D4:.3f}, "
            f"d2 = {SUBGROUP_D2:.3f}.",
            styles["Small"],
        ),
        Paragraph(
            "For subgroup i: Xbar_i = sum(X_ij) / n; R_i = max(X_ij) - min(X_ij). "
            "Xbarbar = sum(Xbar_i) / m; Rbar = sum(R_i) / m.",
            styles["Small"],
        ),
        Paragraph(
            "X-bar chart: UCL = Xbarbar + A2*Rbar; CL = Xbarbar; "
            "LCL = Xbarbar - A2*Rbar.",
            styles["Small"],
        ),
        Paragraph(
            "R chart: UCL = D4*Rbar; CL = Rbar; LCL = D3*Rbar. "
            "Estimated X-bar standard deviation: sigma_hat = Rbar / (d2*sqrt(n)).",
            styles["Small"],
        ),
        Paragraph("Western Electric primer: reading and interpreting the charts", styles["Heading3"]),
        Paragraph(
            f"Read each chart from left to right in {escape(order_description)}. The X-bar chart plots subgroup "
            "averages and tracks process location; the R chart plots within-subgroup ranges and "
            "tracks short-term variation. The center line is the process average (X-bar) or average "
            "range (R); UCL and LCL are statistical control limits, not product specification limits.",
            styles["Small"],
        ),
        Paragraph(
            "On the X-bar chart, investigate any of these Western Electric signals: (1) one point "
            "more than 3 sigma from the center line; (2) at least 2 of 3 consecutive points more "
            "than 2 sigma from the center line on the same side; (3) at least 4 of 5 consecutive "
            "points more than 1 sigma from the center line on the same side; or (4) 8 consecutive "
            "points on the same side of the center line. Sigma zones use sigma_hat shown above.",
            styles["Small"],
        ),
        Paragraph(
            "On the R chart, a point outside its control limits signals a possible change in "
            "within-subgroup variation; Western Electric zone rules are not applied to this chart. "
            "A signal is evidence to investigate a possible special cause, not proof of its cause. "
            "Check measurement consistency, tooling, setup, and process conditions before adjustment. "
            "A stable chart does not by itself establish process capability or conformance to USL/LSL; "
            "handle measurements outside specification under the site's quality procedure.",
            styles["Small"],
        ),
    ])

    story.extend([Paragraph("Validated measurements", styles["Section"])])
    table_data = [["Serial number", "Left", "Right"]]
    table_data.extend([
        [str(row["_serial_label"]), f"{row['left']:.3f}", f"{row['right']:.3f}"]
        for _, row in frame.iterrows()
    ])
    measurement_table = LongTable(table_data, colWidths=[3.6 * inch, 1.8 * inch, 1.8 * inch], repeatRows=1)
    measurement_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#162522")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f6f2")]),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#dce3dc")),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(measurement_table)

    def add_page_number(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#65736f"))
        canvas.drawRightString(letter[0] - 0.55 * inch, 0.32 * inch, f"Page {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=add_page_number, onLaterPages=add_page_number)
    return buffer.getvalue()


#st.markdown('<div class="eyebrow"> \n\n Axle grinding / process control</div>', unsafe_allow_html=True)
title_col, date_col, download_col = st.columns([5, 1.1, 1.5])
with title_col:
    st.title("Grinding Machine Performance Monitor")
pdf_download_slot = download_col.empty()
with date_col:
    current_time = datetime.now(ZoneInfo("Asia/Kolkata"))
    st.markdown(
        f'<div class="date-time">{current_time:%d %b %Y}<br>{current_time:%H:%M:%S}</div>',
        unsafe_allow_html=True,
    )
st.write("Utility to review the axle journal dia measurements on Control Chart")

with st.sidebar:
    st.markdown("### Measurement file")
    uploaded_file = st.file_uploader(
        "Upload an Excel workbook", type=["xlsx", "xls"], help="Required columns: serial number, left, right."
    )
    st.caption("Expected columns: serial number, left, right")
    st.caption("Trend rule: 7 consecutive measurements, all increasing or all decreasing.")

with st.expander("Western Electric SPC rules"):
    st.markdown(
        """
        These are standard signal rules for a control chart, evaluated relative to its centerline and sigma bands:

        1. **One point beyond 3 sigma** on either side of the centerline.
        2. **Two of three consecutive points beyond 2 sigma** on the same side.
        3. **Four of five consecutive points beyond 1 sigma** on the same side.
        4. **Eight consecutive points on one side** of the centerline.

        A signal suggests a possible special cause and should be investigated. USL/LSL are product specification limits, separate from statistical control limits; measurements outside specification require action under the site's quality procedure.

        The left and right measurements are analyzed separately in subgroups of five consecutive valid rows. The X-bar chart evaluates all four Western Electric rules, and the R chart checks ranges against the subgroup-size-five control limits. An incomplete trailing group is excluded from these charts; the individual measurement charts retain their 3 sigma and seven-point trend alerts.
        """
    )

if uploaded_file is None:
    st.info("Upload an Excel workbook to view the control charts and process recommendations.")
    st.stop()

required_columns = ["serial number", "left", "right"]
try:
    workbook = pd.ExcelFile(uploaded_file)
except Exception as error:
    st.error(f"Could not read this Excel workbook: {error}")
    st.stop()

multiple_sheets = len(workbook.sheet_names) > 1
analyze_all_sheets = (
    st.toggle(
        "Analyze all worksheets",
        value=False,
        help="Combine every worksheet, ordered by the date in its worksheet name.",
    )
    if multiple_sheets
    else False
)
if analyze_all_sheets:
    selected_sheets = workbook.sheet_names
    parsed_sheet_dates = {
        sheet_name: pd.to_datetime(sheet_name, errors="coerce")
        for sheet_name in selected_sheets
    }
    invalid_sheet_names = [
        sheet_name for sheet_name, sheet_date in parsed_sheet_dates.items()
        if pd.isna(sheet_date)
    ]
    if invalid_sheet_names:
        st.error(
            "Could not determine chronological order because these worksheet names "
            "are not recognizable dates: " + ", ".join(invalid_sheet_names)
            + ". Rename them to date-like names to analyze all worksheets."
        )
        st.stop()
    sheet_description = "All worksheets (chronological by worksheet-name date)"
    order_description = "chronological worksheet date, then row order"
else:
    selected_sheet = (
        st.selectbox("Worksheet", workbook.sheet_names)
        if multiple_sheets
        else workbook.sheet_names[0]
    )
    selected_sheets = [selected_sheet]
    sheet_description = selected_sheet
    order_description = "upload order"

data_frames = []
empty_sheets = []
try:
    for sheet_order, sheet_name in enumerate(selected_sheets):
        sheet_data = pd.read_excel(workbook, sheet_name=sheet_name)
        sheet_data.columns = [str(column).strip().lower() for column in sheet_data.columns]
        missing_columns = [
            column for column in required_columns if column not in sheet_data.columns
        ]
        if missing_columns:
            raise ValueError(
                f"Worksheet '{sheet_name}' is missing required column(s): "
                + ", ".join(missing_columns)
            )

        sheet_data = sheet_data[required_columns].copy()
        for column in ("left", "right"):
            sheet_data[column] = pd.to_numeric(sheet_data[column], errors="coerce")
        sheet_data = sheet_data.dropna(subset=required_columns).reset_index(drop=True)
        if sheet_data.empty:
            empty_sheets.append(sheet_name)
            continue

        sheet_data["_serial_label"] = sheet_data["serial number"].astype(str)
        if analyze_all_sheets:
            sheet_data["_serial_label"] = (
                sheet_name + " / " + sheet_data["_serial_label"]
            )
            sheet_data["_sheet_date"] = parsed_sheet_dates[sheet_name]
            sheet_data["_sheet_order"] = sheet_order
            sheet_data["_row_order"] = range(len(sheet_data))
        data_frames.append(sheet_data)
except Exception as error:
    st.error(f"Could not read this Excel workbook: {error}")
    st.stop()

if empty_sheets and analyze_all_sheets:
    st.warning(
        "No complete measurement rows were found in: " + ", ".join(empty_sheets)
    )
if not data_frames:
    st.error("No complete rows with a serial number and numeric left/right values were found.")
    st.stop()

data = pd.concat(data_frames, ignore_index=True)
if analyze_all_sheets:
    data = data.sort_values(
        ["_sheet_date", "_sheet_order", "_row_order"], kind="stable"
    ).drop(columns=["_sheet_date", "_sheet_order", "_row_order"])
data = data.reset_index(drop=True)

statistics = {
    measurement: {
        "mean": float(data[measurement].mean()),
        "stddev": float(data[measurement].std(ddof=1)) if len(data) > 1 else float("nan"),
    }
    for measurement in ("left", "right")
}

if len(data) < 2:
    st.warning("At least two valid measurements are needed to calculate standard deviation and control limits.")
    st.stop()

analysis: dict[str, dict[str, object]] = {}
for measurement, summary in statistics.items():
    mean = summary["mean"]
    stddev = summary["stddev"]
    lower_limit = mean - 3 * stddev
    upper_limit = mean + 3 * stddev
    outliers = set(data.index[(data[measurement] < lower_limit) | (data[measurement] > upper_limit)])
    trends = find_trend(data[measurement])
    analysis[measurement] = {
        **summary,
        "lower_limit": lower_limit,
        "upper_limit": upper_limit,
        "outliers": outliers,
        "trends": trends,
    }

subgroup_frames = {measurement: make_subgroups(data, measurement) for measurement in ("left", "right")}
subgroup_analysis: dict[str, dict[str, object]] = {}
for measurement, subgroup_frame in subgroup_frames.items():
    if len(subgroup_frame) < 2:
        continue
    xbar_center = float(subgroup_frame["_xbar"].mean())
    range_center = float(subgroup_frame["_range"].mean())
    xbar_sigma = range_center / (SUBGROUP_D2 * (SUBGROUP_SIZE ** 0.5))
    xbar_lower = xbar_center - XBAR_A2 * range_center
    xbar_upper = xbar_center + XBAR_A2 * range_center
    range_lower = R_D3 * range_center
    range_upper = R_D4 * range_center
    xbar_rule_signals = find_western_electric_signals(subgroup_frame["_xbar"], xbar_center, xbar_sigma)
    xbar_signal_positions = set().union(*xbar_rule_signals.values())
    range_signal_positions = set(
        subgroup_frame.index[
            (subgroup_frame["_range"] < range_lower) | (subgroup_frame["_range"] > range_upper)
        ]
    )
    subgroup_analysis[measurement] = {
        "xbar_center": xbar_center,
        "xbar_sigma": xbar_sigma,
        "xbar_lower": xbar_lower,
        "xbar_upper": xbar_upper,
        "xbar_rule_signals": xbar_rule_signals,
        "xbar_signal_positions": xbar_signal_positions,
        "range_center": range_center,
        "range_lower": range_lower,
        "range_upper": range_upper,
        "range_signal_positions": range_signal_positions,
    }
out_of_spec_count = int(
    ((data["left"] < SPEC_LSL) | (data["left"] > SPEC_USL)).sum()
    + ((data["right"] < SPEC_LSL) | (data["right"] > SPEC_USL)).sum()
)

outlier_count = sum(len(result["outliers"]) for result in analysis.values())
trend_sides = [name for name, result in analysis.items() if result["trends"]]
axis_values = pd.concat(
    [
        data["left"],
        data["right"],
        pd.Series([result["lower_limit"] for result in analysis.values()]),
        pd.Series([result["upper_limit"] for result in analysis.values()]),
        pd.Series([SPEC_LSL, SPEC_USL]),
    ]
)
axis_min_value = float(axis_values.min())
axis_max_value = float(axis_values.max())
axis_span = axis_max_value - axis_min_value
axis_padding = axis_span * 0.05 if axis_span else max(abs(axis_max_value) * 0.05, 0.5)
axis_min = axis_min_value - axis_padding
axis_max = axis_max_value + axis_padding
axis_dtick = (axis_max - axis_min) / 6
axis_min = floor(axis_min / axis_dtick) * axis_dtick
axis_max = ceil(axis_max / axis_dtick) * axis_dtick
left_col, right_col, sample_col = st.columns(3)
left_col.metric("Left mean", f"{statistics['left']['mean']:.3f}")
right_col.metric("Right mean", f"{statistics['right']['mean']:.3f}")
sample_col.metric("Valid measurements", f"{len(data):,}")

if out_of_spec_count:
    st.markdown(
        f'<div class="status-box alert"><div class="status-title">Specification failure · {out_of_spec_count} point(s) outside USL/LSL</div>'
        '<div class="status-copy">Review the red-cross measurements and follow the site quality procedure for nonconforming product.</div></div>',
        unsafe_allow_html=True,
    )
elif outlier_count:
    st.markdown(
        f'<div class="status-box alert"><div class="status-title">STOP MACHINE · {outlier_count} point(s) beyond 3σ</div>'
        '<div class="status-copy">Stop the machine and hand over to maintenance for inspection before resuming production.</div></div>',
        unsafe_allow_html=True,
    )
elif trend_sides:
    sides = " and ".join(side.title() for side in trend_sides)
    st.markdown(
        f'<div class="status-box alert"><div class="status-title">Possible process trend · {sides}</div>'
        '<div class="status-copy">Check setup, tooling, and measurement conditions; inform the process owner and monitor the next measurements closely.</div></div>',
        unsafe_allow_html=True,
    )
else:
    st.markdown(
        '<div class="status-box"><div class="status-title">No 3σ outliers or sustained trend detected</div>'
        '<div class="status-copy">Continue normal operation and routine monitoring.</div></div>',
        unsafe_allow_html=True,
    )

left_chart, right_chart = st.columns(2, gap="large")
for column, measurement in ((left_chart, "left"), (right_chart, "right")):
    result = analysis[measurement]
    with column:
        st.subheader(measurement.title() + " measurement")
        stat_col, dev_col = st.columns(2)
        stat_col.metric("Mean", f"{result['mean']:.3f}")
        dev_col.metric("Std. deviation (sample)", f"{result['stddev']:.3f}")
        st.plotly_chart(
            make_chart(
                data,
                measurement,
                result["mean"],
                result["stddev"],
                result["outliers"],
                result["trends"],
                axis_min,
                axis_max,
                axis_dtick,
                order_description,
            ),
            width="stretch",
            key=f"{measurement}-individual-chart",
        )
        if result["outliers"]:
            labels = ", ".join(data.loc[sorted(result["outliers"]), "_serial_label"].tolist())
            st.error(f"Beyond 3σ: serial number(s) {labels}. Stop machine and hand over for maintenance.")
        elif result["trends"]:
            st.warning("A run of 7 consecutive increases or decreases was detected. Check for process drift and monitor closely.")
        else:
            st.caption("No outliers or sustained trend detected for this measurement.")

st.subheader("X-bar and R charts")
st.caption(
    "Left and right are analyzed independently in groups of five consecutive valid rows in "
    f"{order_description}."
)
incomplete_count = len(data) % SUBGROUP_SIZE
if len(data) < 2 * SUBGROUP_SIZE:
    st.warning("At least 10 valid measurements are needed on each side to form two complete subgroups of five and estimate control limits.")
else:
    if incomplete_count:
        st.info(f"The final {incomplete_count} valid row(s) are excluded from X-bar/R charts because they do not complete a subgroup of five.")
    for measurement in ("left", "right"):
        subgroup_frame = subgroup_frames[measurement]
        result = subgroup_analysis[measurement]
        st.subheader(f"{measurement.title()} X-bar and R charts")
        xbar_col, range_col = st.columns(2, gap="large")
        with xbar_col:
            st.subheader("X-bar chart")
            st.plotly_chart(
                make_subgroup_chart(
                    subgroup_frame,
                    "_xbar",
                    "Subgroup mean",
                    result["xbar_center"],
                    result["xbar_lower"],
                    result["xbar_upper"],
                    result["xbar_signal_positions"],
                    result["xbar_sigma"],
                    order_description,
                ),
                width="stretch",
                key=f"{measurement}-xbar-chart",
            )
        with range_col:
            st.subheader("R chart")
            st.plotly_chart(
                make_subgroup_chart(
                    subgroup_frame,
                    "_range",
                    "Subgroup range",
                    result["range_center"],
                    result["range_lower"],
                    result["range_upper"],
                    result["range_signal_positions"],
                    order_description=order_description,
                ),
                width="stretch",
                key=f"{measurement}-range-chart",
            )

        st.markdown(f"**{measurement.title()} interpretation**")
        if result["range_center"] == 0:
            st.warning(
                f"{measurement.title()} X-bar: all subgroup ranges are zero, so estimated variation and the control zones are degenerate. Verify the measurements and measurement system before interpreting stability."
            )
        elif result["xbar_signal_positions"]:
            detected_rules = [name for name, positions in result["xbar_rule_signals"].items() if positions]
            st.warning(
                f"{measurement.title()} X-bar: Western Electric signal(s) detected ("
                + "; ".join(detected_rules)
                + "). The process average may have shifted or developed a non-random pattern; investigate assignable causes before making adjustments."
            )
        else:
            st.success(f"{measurement.title()} X-bar: no Western Electric signals detected; subgroup averages show no flagged shift or non-random pattern.")

        if result["range_signal_positions"]:
            labels = ", ".join(
                subgroup_frame.loc[sorted(result["range_signal_positions"]), "_subgroup_label"].tolist()
            )
            st.warning(
                f"{measurement.title()} R: subgroup range(s) for {labels} fall outside the control limits. Within-subgroup variability may have changed; check measurement consistency, tooling, and process conditions."
            )
        else:
            st.success(f"{measurement.title()} R: all subgroup ranges are within control limits; within-subgroup variability appears stable.")

st.subheader("X-bar/R parameters and formulas")
parameter_col, formula_col = st.columns([1, 2], gap="large")
with parameter_col:
    parameter_table = pd.DataFrame({
        "Parameter": ["Subgroup size (n)", "Complete subgroups (m)", "A2", "D3", "D4", "d2"],
        "Value": [
            str(SUBGROUP_SIZE),
            str(len(subgroup_frames["left"])),
            f"{XBAR_A2:.3f}",
            f"{R_D3:.3f}",
            f"{R_D4:.3f}",
            f"{SUBGROUP_D2:.3f}",
        ],
    })
    parameter_style = parameter_table.style.set_properties(**{"color": "#000000"})
    parameter_style = parameter_style.set_table_styles([
        {
            "selector": "th",
            "props": [
                ("color", "#000000"),
                ("font-weight", "bold"),
                ("background-color", "#e8f1ec"),
            ],
        },
    ])
    st.table(parameter_style)
with formula_col:
    st.markdown("**X-bar chart limits**")
    st.latex(r"\bar{\bar{X}} = \frac{1}{m}\sum_{i=1}^{m}\bar{X}_i, \qquad \bar{R} = \frac{1}{m}\sum_{i=1}^{m}R_i")
    st.latex(r"\mathrm{UCL}_{\bar{X}} = \bar{\bar{X}} + A_2\bar{R}, \qquad \mathrm{CL}_{\bar{X}} = \bar{\bar{X}}, \qquad \mathrm{LCL}_{\bar{X}} = \bar{\bar{X}} - A_2\bar{R}")
    st.markdown("**R chart limits**")
    st.latex(r"\mathrm{UCL}_{R} = D_4\bar{R}, \qquad \mathrm{CL}_{R} = \bar{R}, \qquad \mathrm{LCL}_{R} = D_3\bar{R}")
    st.markdown("**Western Electric zone sigma estimate for the X-bar chart**")
    st.latex(r"\hat{\sigma}_{\bar{X}} = \frac{\bar{R}}{d_2\sqrt{n}}")

with st.expander("Validated measurements"):
    validated_measurements = data[required_columns].copy()
    validated_measurements["serial number"] = data["_serial_label"]
    st.dataframe(validated_measurements, width="stretch", hide_index=True)

pdf_bytes = build_pdf_report(
    data,
    analysis,
    statistics,
    subgroup_frames,
    subgroup_analysis,
    outlier_count,
    trend_sides,
    axis_min,
    axis_max,
    uploaded_file.name,
    sheet_description,
    current_time,
    order_description,
)
pdf_download_slot.download_button(
    "Download PDF",
    data=pdf_bytes,
    file_name=f"axle_process_report_{current_time:%Y%m%d}.pdf",
    mime="application/pdf",
    width="stretch",
    type="primary",
)
