# Axle Grinding Process Monitor

Upload an Excel workbook to review left and right axle measurements with three-sigma control charts. The app reports each measurement's mean and sample standard deviation, marks measurements outside USL/LSL with red crosses, and flags sustained monotonic trends.

The app also displays separate X-bar and R charts for left and right measurements. Each chart uses subgroups of five consecutive valid rows in analysis order (upload order for one worksheet, or date-ordered worksheet sequence when all sheets are included). The X-bar charts evaluate all four Western Electric rules; the R charts evaluate ranges against subgroup-size-five control limits. An incomplete trailing subgroup is excluded, and conclusions summarize signals and potential process-stability concerns.

The downloadable PDF report includes the X-bar and R plots, calculated chart limits, subgroup constants and formulas, and a primer on reading and interpreting Western Electric signals. At least two complete subgroups are required to calculate and display these charts in the report.

## Workbook format

Include these column headers in each worksheet: `serial number`, `left`, and `right`. Headers are case-insensitive. Rows without a serial number or numeric left/right values are omitted from the analysis. If the workbook has multiple sheets, select one worksheet or turn on **Analyze all worksheets**. In all-worksheet mode, worksheet names must be recognizable dates; worksheets are combined in chronological name-date order, preserving row order within each worksheet. The charts, calculated parameters, and downloadable PDF then use the combined measurements.

The control limits are calculated independently for left and right as mean ± 3 times the sample standard deviation. A sequence of seven consecutive increases or decreases is flagged as a possible trend. Any point beyond a control limit triggers a recommendation to stop the machine and hand the process over to maintenance; a trend without an outlier prompts a process check and closer monitoring.

## Run locally

Install `uv` if it is not already available, then run:

```
uv sync
uv run streamlit run streamlit_app.py
```
