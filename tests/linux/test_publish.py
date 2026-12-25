"""Google Driveへの保存のテスト（sbx.linux.publish）"""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes import GB, FakeDrive

from sbx.common import envelope as env
from sbx.linux import collect as col
from sbx.linux import publish as pub
from sbx.linux.config import DriveConfig

pytestmark = pytest.mark.asyncio

TASK_ID = "t-20261202-0001"
CONFIG = DriveConfig(
    reports_folder="sbx-reports", artifacts_folder="sbx-artifacts", warn_bytes=12 * GB
)


def package(tmp_path: Path, *, report: bool = True, artifacts: bool = True) -> col.Package:
    tmp_path.mkdir(parents=True, exist_ok=True)
    report_path = None
    if report:
        report_path = tmp_path / "report.md"
        report_path.write_text("終わりました", encoding="utf-8")
    files: tuple[Path, ...] = ()
    if artifacts:
        (tmp_path / "project.zip").write_bytes(b"PK fake zip")
        (tmp_path / "manifest.json").write_text('{"v":1}', encoding="utf-8")
        files = (tmp_path / "project.zip", tmp_path / "manifest.json")
    return col.Package(task_id=TASK_ID, report=report_path, artifacts=files)


async def publish(drive: FakeDrive, pkg: col.Package) -> col.PublishResult:
    return await pub.DrivePublisher(drive=drive, config=CONFIG)(pkg)


# --- 保存先 ---


async def test_folders_are_made_on_the_first_run(tmp_path: Path) -> None:
    drive = FakeDrive()
    await publish(drive, package(tmp_path))
    assert drive.folder_id("sbx-reports", None) is not None
    assert drive.folder_id("sbx-artifacts", None) is not None
    assert drive.folder_id(TASK_ID, drive.folder_id("sbx-artifacts", None)) is not None


async def test_existing_folders_are_reused(tmp_path: Path) -> None:
    drive = FakeDrive()
    reports = drive.add_folder("sbx-reports", None)
    artifacts = drive.add_folder("sbx-artifacts", None)
    await publish(drive, package(tmp_path))
    assert [f.name for f in drive.folders()] == ["sbx-reports", "sbx-artifacts", TASK_ID]
    assert drive.child(reports, f"{TASK_ID}.md") is not None
    assert drive.child(drive.folder_id(TASK_ID, artifacts), "project.zip") is not None


async def test_oldest_folder_is_used_when_names_repeat(tmp_path: Path) -> None:
    drive = FakeDrive()
    oldest = drive.add_folder("sbx-reports", None)
    drive.add_folder("sbx-reports", None)
    await publish(drive, package(tmp_path))
    assert drive.child(oldest, f"{TASK_ID}.md") is not None


async def test_folder_with_the_same_name_inside_another_folder_is_not_used(
    tmp_path: Path,
) -> None:
    drive = FakeDrive()
    other = drive.add_folder("other", None)
    drive.add_folder("sbx-reports", other)
    await publish(drive, package(tmp_path))
    root_reports = drive.folder_id("sbx-reports", None)
    assert root_reports is not None
    assert drive.child(root_reports, f"{TASK_ID}.md") is not None


async def test_file_with_folder_name_is_not_taken_as_the_folder(tmp_path: Path) -> None:
    drive = FakeDrive()
    drive.add_file("sbx-reports", None, b"not a folder")
    await publish(drive, package(tmp_path))
    assert drive.folder_id("sbx-reports", None) is not None


# --- 保存する内容 ---


async def test_report_and_artifacts_are_uploaded_where_the_documents_say(tmp_path: Path) -> None:
    drive = FakeDrive()
    result = await publish(drive, package(tmp_path))
    reports = drive.folder_id("sbx-reports", None)
    task_folder = drive.folder_id(TASK_ID, drive.folder_id("sbx-artifacts", None))
    assert reports is not None and task_folder is not None
    report_id = drive.child(reports, f"{TASK_ID}.md")
    assert report_id is not None
    assert drive.content(report_id) == "終わりました".encode()
    zip_id = drive.child(task_folder, "project.zip")
    manifest_id = drive.child(task_folder, "manifest.json")
    assert zip_id is not None and manifest_id is not None
    assert drive.content(zip_id) == b"PK fake zip"
    assert drive.mime(report_id) == "text/markdown"
    assert drive.mime(zip_id) == "application/zip"
    assert drive.mime(manifest_id) == "application/json"
    assert result.location == env.Location(report=report_id, artifacts=task_folder)
    assert result.warnings == ()


async def test_artifacts_go_up_first_and_the_report_last(tmp_path: Path) -> None:
    drive = FakeDrive()
    await publish(drive, package(tmp_path))
    assert drive.uploads[-1] == f"{TASK_ID}.md"
    assert set(drive.uploads[:-1]) == {"project.zip", "manifest.json"}


async def test_report_only_when_there_are_no_artifacts(tmp_path: Path) -> None:
    """上限を超えた場合は、報告だけを保存する。作業のフォルダーは空で作成する。"""
    drive = FakeDrive()
    result = await publish(drive, package(tmp_path, artifacts=False))
    assert drive.uploads == [f"{TASK_ID}.md"]
    assert result.location is not None
    assert drive.children(result.location.artifacts) == []


async def test_without_report_artifacts_go_up_but_there_is_no_location(tmp_path: Path) -> None:
    """報告に認証情報が含まれるため、保存しない場合

    保存先には報告のIDが必要なので、保存先を返さない。
    """
    drive = FakeDrive()
    result = await publish(drive, package(tmp_path, report=False))
    assert set(drive.uploads) == {"project.zip", "manifest.json"}
    assert result.location is None
    assert result.warnings == ()


# --- 再度の保存 ---


async def test_uploading_again_replaces_the_content_without_duplicates(tmp_path: Path) -> None:
    drive = FakeDrive()
    first = await publish(drive, package(tmp_path / "1"))
    pkg = package(tmp_path / "2")
    assert pkg.report is not None
    pkg.report.write_text("書き直しました", encoding="utf-8")
    second = await publish(drive, pkg)
    assert second.location == first.location
    assert second.location is not None
    assert drive.content(second.location.report) == "書き直しました".encode()
    assert len(drive.files()) == 3
    assert len(drive.folders()) == 3


# --- 失敗 ------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["find", "create_folder", "create_file", "update_file"])
async def test_drive_failure_gives_warning_and_no_location(tmp_path: Path, step: str) -> None:
    drive = FakeDrive()
    if step == "update_file":
        await publish(drive, package(tmp_path / "1"))
    drive.fail_steps.add(step)
    result = await publish(drive, package(tmp_path / "2"))
    assert result.location is None
    assert result.warnings == (pub.UPLOAD_FAILED,)


async def test_report_is_not_uploaded_after_an_artifact_failed(tmp_path: Path) -> None:
    """作業完了.md は最後。成果物で失敗したら作業完了.md は上げない。"""
    drive = FakeDrive()
    drive.fail_names.add("manifest.json")
    await publish(drive, package(tmp_path))
    assert f"{TASK_ID}.md" not in drive.uploads


# --- 容量 ------------------------------------------------------------------------


async def test_usage_over_the_warning_line_is_warned(tmp_path: Path) -> None:
    drive = FakeDrive()
    drive.used = 13 * GB
    result = await publish(drive, package(tmp_path))
    assert result.location is not None
    assert len(result.warnings) == 1
    assert "13.0GB" in result.warnings[0] and "12.0GB" in result.warnings[0]


async def test_usage_under_the_warning_line_is_not_warned(tmp_path: Path) -> None:
    drive = FakeDrive()
    drive.used = 12 * GB - 1
    assert (await publish(drive, package(tmp_path))).warnings == ()


async def test_usage_is_read_after_uploading(tmp_path: Path) -> None:
    drive = FakeDrive()
    drive.used = 12 * GB - 5
    await publish(drive, package(tmp_path))
    assert drive.used_reads == 1
    assert drive.used_read_after == len(drive.uploads)


async def test_usage_is_warned_even_when_uploading_failed(tmp_path: Path) -> None:
    drive = FakeDrive()
    drive.used = 15 * GB
    drive.fail_steps.add("create_file")
    result = await publish(drive, package(tmp_path))
    assert result.warnings[0] == pub.UPLOAD_FAILED
    assert len(result.warnings) == 2


async def test_usage_that_cannot_be_read_is_ignored(tmp_path: Path) -> None:
    drive = FakeDrive()
    drive.fail_steps.add("used_bytes")
    result = await publish(drive, package(tmp_path))
    assert result.location is not None
    assert result.warnings == ()
