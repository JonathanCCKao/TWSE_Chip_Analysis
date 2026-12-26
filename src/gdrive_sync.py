"""
Google Drive Cloud Synchronization Module for Chip Analysis System
==================================================================
Supports headless automated file uploads and backups to Google Drive using
Google Cloud Service Account credentials in GitHub Actions / cloud runners.

Environment Variables:
- GDRIVE_SERVICE_ACCOUNT_KEY: JSON string or path to service account credentials.
- GDRIVE_FOLDER_ID: The root target folder ID in Google Drive shared with the service account.
"""

import io
import os
import sys
import json
import logging
import argparse
import tempfile
from pathlib import Path
from datetime import datetime
from typing import Optional, Dict, Any, List

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.picks_io import resolve_key_dir

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger("GDriveSync")

# Google Client Library imports
try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
    GDRIVE_AVAILABLE = True
except ImportError:
    GDRIVE_AVAILABLE = False


class GoogleDriveSync:
    """Manages headless file upload and folder structure in Google Drive."""

    SCOPES = ['https://www.googleapis.com/auth/drive']
    DEFAULT_PROJECT_FOLDER_NAME = "台股籌碼戰情報告"
    LOCAL_FOLDER_ID_PATH = resolve_key_dir() / "gdrive_folder_id.txt"

    def __init__(self, service_account_key: Optional[str] = None, root_folder_id: Optional[str] = None, dry_run: bool = False):
        self.dry_run = dry_run
        resolved_root = root_folder_id or os.environ.get("GDRIVE_FOLDER_ID")
        if not resolved_root and self.LOCAL_FOLDER_ID_PATH.exists():
            try:
                txt = self.LOCAL_FOLDER_ID_PATH.read_text(encoding="utf-8").strip()
                if txt:
                    resolved_root = txt
            except Exception as e:
                logger.warning(f"⚠️ 讀取本地 GDrive Folder ID 失敗: {e}")
        self.root_folder_id = resolved_root
        self.service_account_key = service_account_key or os.environ.get("GDRIVE_SERVICE_ACCOUNT_KEY")
        self.service = None
        self._folder_cache: Dict[str, str] = {}  # "parent_id/folder_name" -> folder_id

        if not self.dry_run:
            self._init_service()
            if self.service and not self.root_folder_id:
                self._resolve_default_project_folder()

    def _resolve_default_project_folder(self) -> Optional[str]:
        """Resolve the canonical project folder (`台股籌碼戰情報告`) so local & cloud share one Drive root."""
        try:
            q = (
                f"name = '{self.DEFAULT_PROJECT_FOLDER_NAME}' and "
                "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            results = self.service.files().list(
                q=q,
                spaces='drive',
                fields='files(id, name)',
                pageSize=5,
            ).execute()
            files = results.get('files', [])
            if files:
                self.root_folder_id = files[0]['id']
                logger.info(f"📁 已自動定位專案雲端根目錄: '{self.DEFAULT_PROJECT_FOLDER_NAME}' (ID: {self.root_folder_id})")
                return self.root_folder_id
        except Exception as e:
            logger.warning(f"⚠️ 自動定位專案雲端根目錄 '{self.DEFAULT_PROJECT_FOLDER_NAME}' 失敗: {e}")
        return None

    def _init_service(self):
        if not GDRIVE_AVAILABLE:
            raise ImportError(
                "google-api-python-client or google-auth is not installed. "
                "Please run: pip install google-api-python-client google-auth"
            )

        # 優先策略 1: 使用者個人 OAuth 2.0 (享有個人 15GB 空間，支援無人值守)
        refresh_token = os.environ.get("GDRIVE_REFRESH_TOKEN")
        client_id = os.environ.get("GDRIVE_CLIENT_ID")
        client_secret = os.environ.get("GDRIVE_CLIENT_SECRET")
        if refresh_token and client_id and client_secret:
            try:
                from google.oauth2.credentials import Credentials
                creds = Credentials(
                    token=None,
                    refresh_token=refresh_token,
                    token_uri="https://oauth2.googleapis.com/token",
                    client_id=client_id,
                    client_secret=client_secret,
                    scopes=self.SCOPES
                )
                self.service = build('drive', 'v3', credentials=creds, cache_discovery=False)
                logger.info("✅ 成功連線 Google Drive API (使用者個人 OAuth 鑑權完成，15GB 個人空間)")
                return
            except Exception as e:
                logger.warning(f"⚠️ 個人 OAuth 連線失敗: {e}，嘗試備用方案")

        # 優先策略 2: 本地使用者授權檔案
        user_token_cand = resolve_key_dir() / "gdrive_user_token.json"
        if user_token_cand.exists():
            try:
                from google.oauth2.credentials import Credentials
                info = json.loads(user_token_cand.read_text(encoding='utf-8'))
                creds = Credentials.from_authorized_user_info(info, scopes=self.SCOPES)
                self.service = build('drive', 'v3', credentials=creds, cache_discovery=False)
                logger.info("✅ 成功連線 Google Drive API (本地使用者授權檔鑑權完成)")
                return
            except Exception as e:
                logger.warning(f"⚠️ 本地授權檔讀取失敗: {e}")

        # 優先策略 3: 服務帳戶 Service Account
        if not self.service_account_key:
            # Check local file fallback
            local_candidates = [
                resolve_key_dir() / "gdrive_service_account.json",
                Path("service_account.json"),
                Path(".secrets/service_account.json"),
                Path("../service_account.json")
            ]
            for cand in local_candidates:
                if cand.exists():
                    self.service_account_key = str(cand)
                    break

        if not self.service_account_key:
            logger.error("❌ 未檢測到有效 Google Drive 金鑰（OAuth / 本地授權檔 / Service Account 皆不可用）")
            self.service = None
            return

        try:
            # Check if service_account_key is a valid JSON string or a file path
            if self.service_account_key.strip().startswith("{"):
                info = json.loads(self.service_account_key)
                creds = service_account.Credentials.from_service_account_info(info, scopes=self.SCOPES)
            else:
                key_path = Path(self.service_account_key)
                if not key_path.exists():
                    raise FileNotFoundError(f"Service account file not found: {self.service_account_key}")
                creds = service_account.Credentials.from_service_account_file(str(key_path), scopes=self.SCOPES)

            self.service = build('drive', 'v3', credentials=creds, cache_discovery=False)
            logger.info("✅ 成功連線 Google Drive API (服務帳戶鑑權完成)")
        except Exception as e:
            logger.error(f"❌ 初始化 Google Drive 服務失敗: {e}")
            raise

    def get_or_create_folder(self, folder_name: str, parent_id: Optional[str] = None) -> Optional[str]:
        """Gets or creates a subfolder under parent_id in Google Drive."""
        pid = parent_id or self.root_folder_id
        cache_key = f"{pid}/{folder_name}"
        if cache_key in self._folder_cache:
            return self._folder_cache[cache_key]

        if self.dry_run:
            logger.info(f"[DRY-RUN] 確保雲端資料夾存在: '{folder_name}' (父資料夾 ID: {pid})")
            folder_id = f"mock_folder_{folder_name}"
            self._folder_cache[cache_key] = folder_id
            return folder_id

        # Query existing folder
        query = f"name = '{folder_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if pid:
            query += f" and '{pid}' in parents"

        try:
            results = self.service.files().list(
                q=query,
                spaces='drive',
                fields='files(id, name)',
                pageSize=5
            ).execute()
            files = results.get('files', [])

            if files:
                folder_id = files[0]['id']
                self._folder_cache[cache_key] = folder_id
                return folder_id

            # Create new folder
            file_metadata = {
                'name': folder_name,
                'mimeType': 'application/vnd.google-apps.folder'
            }
            if pid:
                file_metadata['parents'] = [pid]

            folder = self.service.files().create(body=file_metadata, fields='id').execute()
            folder_id = folder.get('id')
            logger.info(f"📁 於 Google Drive 建立新資料夾: '{folder_name}' (ID: {folder_id})")
            self._folder_cache[cache_key] = folder_id
            return folder_id
        except Exception as e:
            logger.error(f"❌ 建立/搜尋資料夾 '{folder_name}' 失敗: {e}")
            raise

    def upload_file(self, local_path: Path, parent_folder_id: Optional[str] = None, mime_type: Optional[str] = None) -> Optional[str]:
        """Uploads or updates a file in the specified Google Drive folder."""
        if not local_path.exists():
            logger.error(f"❌ 本地檔案不存在: {local_path}")
            return None

        pid = parent_folder_id or self.root_folder_id
        file_name = local_path.name

        if self.dry_run:
            logger.info(f"[DRY-RUN] 上傳檔案 '{file_name}' ({local_path.stat().st_size:,} bytes) 至資料夾 {pid}")
            return f"mock_file_{file_name}"

        # Determine MIME type
        if not mime_type:
            if file_name.endswith('.html'):
                mime_type = 'text/html'
            elif file_name.endswith('.db') or file_name.endswith('.sqlite'):
                mime_type = 'application/octet-stream'
            elif file_name.endswith('.json'):
                mime_type = 'application/json'
            else:
                mime_type = 'application/octet-stream'

        try:
            # Check if file already exists in target parent
            query = f"name = '{file_name}' and trashed = false"
            if pid:
                query += f" and '{pid}' in parents"

            results = self.service.files().list(
                q=query,
                spaces='drive',
                fields='files(id, name)',
                pageSize=5
            ).execute()
            files = results.get('files', [])

            media = MediaFileUpload(str(local_path), mimetype=mime_type, resumable=True)

            if files:
                # Update existing file
                existing_id = files[0]['id']
                updated = self.service.files().update(
                    fileId=existing_id,
                    media_body=media,
                    fields='id, name, webViewLink'
                ).execute()
                logger.info(f"🔄 [覆蓋更新成功] {file_name} -> ID: {updated.get('id')}")
                return updated.get('id')
            else:
                # Create new file
                metadata = {'name': file_name}
                if pid:
                    metadata['parents'] = [pid]
                created = self.service.files().create(
                    body=metadata,
                    media_body=media,
                    fields='id, name, webViewLink'
                ).execute()
                logger.info(f"📤 [上傳新檔成功] {file_name} -> ID: {created.get('id')}")
                return created.get('id')
        except Exception as e:
            logger.error(f"❌ 上傳檔案 '{file_name}' 失敗: {e}")
            raise

    def sync_daily_reports(self, target_date_str: Optional[str] = None, stock_id: Optional[str] = None) -> List[str]:
        """Scans reports directory and syncs matching reports to Google Drive under YYYY-MM folder structure."""
        reports_dir = Path("reports")
        if not reports_dir.exists():
            logger.warning("⚠️ 本地 reports 資料夾不存在")
            return []

        if not self.dry_run and not self.service:
            logger.error("❌ Google Drive 未連線，無法同步戰情報告（未啟用假 Dry-run 掩蓋）")
            return []

        uploaded_ids = []
        # Find HTML report files
        query_pattern = f"*{target_date_str}*.html" if target_date_str else "*.html"
        ym_tag = target_date_str[:6] if (target_date_str and len(target_date_str) >= 6) else ""

        for stock_folder in reports_dir.iterdir():
            if not stock_folder.is_dir():
                continue
            if stock_id and stock_folder.name != stock_id:
                continue

            # 1) 同步 1 層特殊報表 (reports/screener/*.html, reports/elite_radar/*.html)
            if not stock_id and stock_folder.name in ("screener", "elite_radar"):
                for html_file in sorted(stock_folder.glob(query_pattern)):
                    reports_root_id = self.get_or_create_folder("reports")
                    sub_gdir_id = self.get_or_create_folder(stock_folder.name, parent_id=reports_root_id)
                    fid = self.upload_file(html_file, parent_folder_id=sub_gdir_id, mime_type='text/html')
                    if fid:
                        uploaded_ids.append(fid)

            for month_folder in stock_folder.iterdir():
                if not month_folder.is_dir():
                    continue
                if stock_folder.name == "elite_radar" and month_folder.name == "calibration":
                    cal_pattern = f"calibration_*{ym_tag}*.html" if ym_tag else "calibration_*.html"
                    for html_file in sorted(month_folder.glob(cal_pattern)):
                        reports_root_id = self.get_or_create_folder("reports")
                        er_id = self.get_or_create_folder("elite_radar", parent_id=reports_root_id)
                        cal_id = self.get_or_create_folder("calibration", parent_id=er_id)
                        fid = self.upload_file(html_file, parent_folder_id=cal_id, mime_type='text/html')
                        if fid:
                            uploaded_ids.append(fid)
                    continue

                for html_file in month_folder.glob(query_pattern):
                    # Destination in Drive: <root>/reports/<stock_id>/<YYYY-MM>/
                    reports_root_id = self.get_or_create_folder("reports")
                    stock_gdir_id = self.get_or_create_folder(stock_folder.name, parent_id=reports_root_id)
                    month_gdir_id = self.get_or_create_folder(month_folder.name, parent_id=stock_gdir_id)

                    fid = self.upload_file(html_file, parent_folder_id=month_gdir_id, mime_type='text/html')
                    if fid:
                        uploaded_ids.append(fid)

        logger.info(f"🎉 報告同步完成，共上傳/更新 {len(uploaded_ids)} 份戰情報告")
        return uploaded_ids

    def backup_database(self, db_path: Path = Path("data/chips.db")) -> Optional[str]:
        """Backs up the SQLite database file to Google Drive under 'db_backups' folder."""
        if not self.dry_run and not self.service:
            logger.error("❌ Google Drive 未連線，資料庫備份未執行（未啟用假 Dry-run 掩蓋）")
            return None
        if not db_path.exists():
            logger.warning(f"⚠️ 資料庫檔案不存在: {db_path}")
            return None

        backup_root_id = self.get_or_create_folder("db_backups")
        today_str = datetime.now().strftime("%Y%m%d")
        
        # Upload current latest db
        fid = self.upload_file(db_path, parent_folder_id=backup_root_id)
        logger.info(f"💾 資料庫主檔同步完成: {db_path.name}")
        return fid

    def _find_folder_id(self, folder_name: str, parent_id: Optional[str] = None) -> Optional[str]:
        """Look up folder ID without creating it. Returns None if not found or unavailable."""
        if self.dry_run or not self.service:
            return None
        pid = parent_id or self.root_folder_id
        cache_key = f"{pid}/{folder_name}"
        if cache_key in self._folder_cache:
            return self._folder_cache[cache_key]
        query = f"name = '{folder_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if pid:
            query += f" and '{pid}' in parents"
        try:
            results = self.service.files().list(
                q=query,
                spaces='drive',
                fields='files(id, name)',
                pageSize=5,
            ).execute()
            files = results.get('files', [])
            if files:
                fid = files[0]['id']
                self._folder_cache[cache_key] = fid
                return fid
            return None
        except Exception as e:
            logger.warning(f"⚠️ 搜尋資料夾 '{folder_name}' 失敗: {e}")
            return None

    def download_file_bytes(self, file_name: str, parent_folder_id: Optional[str] = None) -> Optional[bytes]:
        """Download raw bytes for a named file inside parent_folder_id. Returns None if missing."""
        if self.dry_run or not self.service:
            return None
        pid = parent_folder_id or self.root_folder_id
        query = f"name = '{file_name}' and trashed = false"
        if pid:
            query += f" and '{pid}' in parents"
        try:
            results = self.service.files().list(
                q=query,
                spaces='drive',
                fields='files(id, name)',
                pageSize=5,
            ).execute()
            files = results.get('files', [])
            if not files:
                return None
            file_id = files[0]['id']
            req = self.service.files().get_media(fileId=file_id)
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, req)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            return buf.getvalue()
        except Exception as e:
            logger.warning(f"⚠️ 下載檔案 '{file_name}' 失敗: {e}")
            return None

    def download_json_content(
        self,
        file_name: str,
        folder_name: str = "_private_portfolio",
    ) -> Optional[Any]:
        """Download and decode a JSON file from a private subfolder in Google Drive."""
        if self.dry_run or not self.service:
            return None
        fid = self._find_folder_id(folder_name) if folder_name else self.root_folder_id
        if not fid:
            return None
        raw = self.download_file_bytes(file_name, parent_folder_id=fid)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as e:
            logger.warning(f"⚠️ 解析雲端 JSON '{folder_name}/{file_name}' 失敗: {e}")
            return None

    def upload_json_content(
        self,
        file_name: str,
        payload: Any,
        folder_name: str = "_private_portfolio",
    ) -> Optional[str]:
        """Serialize payload as UTF-8 JSON and upload/overwrite into a private Google Drive subfolder."""
        if self.dry_run:
            logger.info(f"[DRY-RUN] 上傳私密 JSON '{folder_name}/{file_name}'")
            return f"mock_file_{file_name}"
        if not self.service:
            logger.warning(f"⚠️ Google Drive 未連線，無法上傳 '{folder_name}/{file_name}'")
            return None
        fid = self.get_or_create_folder(folder_name) if folder_name else self.root_folder_id
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".json",
                prefix="gd_json_",
                delete=False,
            ) as tmp:
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp_path = Path(tmp.name)
            # Upload using the exact target filename by copying into a clean temp dir
            with tempfile.TemporaryDirectory() as td:
                named_path = Path(td) / file_name
                named_path.write_text(tmp_path.read_text(encoding="utf-8"), encoding="utf-8")
                return self.upload_file(named_path, parent_folder_id=fid, mime_type="application/json")
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def main():
    parser = argparse.ArgumentParser(description="Google Drive Sync for TWSE Chip Reports")
    parser.add_argument("--sync-reports", action="store_true", help="Sync latest HTML reports")
    parser.add_argument("--backup-db", action="store_true", help="Backup SQLite chips.db")
    parser.add_argument("--date", type=str, help="Target report date filter (YYYYMMDD)")
    parser.add_argument("--stock", type=str, help="Filter specific stock ID")
    parser.add_argument("--folder-id", type=str, help="Google Drive Root Folder ID")
    parser.add_argument("--dry-run", action="store_true", help="Perform a dry run without actual API calls")
    args = parser.parse_args()

    sync = GoogleDriveSync(root_folder_id=args.folder_id, dry_run=args.dry_run)
    if not args.dry_run and not sync.service:
        logger.error("❌ Google Drive 驗證失敗或未連線，中止同步（exit 1）。")
        raise SystemExit(1)

    ok = True
    # 若指定了 --sync-reports 或 --date，或兩者旗標皆未指定時，均執行報告同步
    if args.sync_reports or args.date or not (args.sync_reports or args.backup_db):
        sync.sync_daily_reports(target_date_str=args.date, stock_id=args.stock)

    if args.backup_db or not (args.sync_reports or args.backup_db):
        db_res = sync.backup_database()
        if not args.dry_run and not db_res:
            logger.error("❌ Google Drive chips.db 備份失敗（exit 1）。")
            ok = False

    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
