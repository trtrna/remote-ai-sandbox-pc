"""成果物をGoogle Driveに保存する。

成果物を ``sbx-artifacts/<作業ID>/`` に保存した後、報告を ``sbx-reports/<作業ID>.md`` として
保存する。

- フォルダーは名前で探し、なければ作成する。複数ある場合は最も古いものを使う
- 同じ名前のファイルがあれば内容を置き換える。異常終了後に再度保存しても重複しない
- 保存できない場合は、作業の結果を変えずに警告する。再度の保存は行わない
- 使用量が設定した値を超えたら警告する
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Final

from sbx.common import envelope as env
from sbx.linux.collect import Package, PublishResult
from sbx.linux.config import DriveConfig
from sbx.linux.ports import Drive, DriveError

log = logging.getLogger(__name__)

UPLOAD_FAILED: Final = "Google Driveに保存できませんでした"
_GB: Final = 1_000_000_000

_MIME_TYPES: Final = {
    ".md": "text/markdown",
    ".zip": "application/zip",
    ".json": "application/json",
}


def _mime_type(name: str) -> str:
    return _MIME_TYPES.get(Path(name).suffix, "application/octet-stream")


class DrivePublisher:
    """成果物をGoogle Driveに保存する（:data:`sbx.linux.collect.Publish`）。"""

    def __init__(self, *, drive: Drive, config: DriveConfig) -> None:
        self.drive = drive
        self.config = config

    async def __call__(self, package: Package) -> PublishResult:
        warnings: list[str] = []
        location = None
        try:
            location = await self._upload(package)
        except DriveError:
            log.exception("uploading %s to drive failed", package.task_id)
            warnings.append(UPLOAD_FAILED)
        # 保存後の使用量を確認する（容量不足で失敗した可能性もあるため、失敗した場合も確認する）
        capacity = await self._capacity_warning()
        if capacity is not None:
            warnings.append(capacity)
        return PublishResult(location=location, warnings=tuple(warnings))

    async def _upload(self, package: Package) -> env.Location | None:
        reports = await self._folder(self.config.reports_folder, None)
        artifacts_root = await self._folder(self.config.artifacts_folder, None)
        task_folder = await self._folder(package.task_id, artifacts_root)
        # 成果物を先に保存する
        for path in package.artifacts:
            await self._put(path.name, task_folder, path)
        # 報告を最後に保存する
        if package.report is None:
            return None
        report_id = await self._put(f"{package.task_id}.md", reports, package.report)
        return env.Location(report=report_id, artifacts=task_folder)

    async def _folder(self, name: str, parent: str | None) -> str:
        found = await self.drive.find(name, parent, folder=True)
        if found is not None:
            return found
        return await self.drive.create_folder(name, parent)

    async def _put(self, name: str, parent: str, path: Path) -> str:
        mime_type = _mime_type(name)
        found = await self.drive.find(name, parent, folder=False)
        if found is not None:
            await self.drive.update_file(found, path, mime_type)
            return found
        return await self.drive.create_file(name, parent, path, mime_type)

    async def _capacity_warning(self) -> str | None:
        try:
            used = await self.drive.used_bytes()
        except DriveError:
            log.warning("could not read drive usage", exc_info=True)
            return None
        if used < self.config.warn_bytes:
            return None
        return (
            f"Google Driveの使用量が {used / _GB:.1f}GB になりました"
            f"（警告の基準：{self.config.warn_bytes / _GB:.1f}GB）"
        )
