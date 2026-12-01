"""Mithra readiness study engine: ingestion, calibration, and HTML/PDF reporting."""

from app.study.calibrate import CalibrationResult, calibrate_dataset
from app.study.ingest import (
    SITE_DATA_LABEL,
    SYNTHETIC_LABEL,
    CurtailCommand,
    SiteDataset,
    SiteSample,
    generate_synthetic_dataset,
    load_dataset_csv,
    parse_dataset_csv,
    save_dataset_csv,
)
from app.study.report import (
    EventEvaluation,
    StudyReport,
    render_html_report,
    render_pdf_report,
    run_study,
    write_study_reports,
)

__all__ = [
    "SITE_DATA_LABEL",
    "SYNTHETIC_LABEL",
    "CalibrationResult",
    "CurtailCommand",
    "EventEvaluation",
    "SiteDataset",
    "SiteSample",
    "StudyReport",
    "calibrate_dataset",
    "generate_synthetic_dataset",
    "load_dataset_csv",
    "parse_dataset_csv",
    "render_html_report",
    "render_pdf_report",
    "run_study",
    "save_dataset_csv",
    "write_study_reports",
]
