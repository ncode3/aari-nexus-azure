"""Stage Azure Week 2 originals or import an already staged packet locally."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["download", "verify", "import"])
    parser.add_argument("--staging", type=Path, required=True)
    parser.add_argument("--account-url")
    parser.add_argument("--browser-login", action="store_true",
                        help="Open Microsoft sign-in for a manual download on this computer")
    parser.add_argument("--container", default="artifacts")
    parser.add_argument("--proof", type=Path)
    args = parser.parse_args()
    if args.browser_login and args.action != "download":
        parser.error("--browser-login is only available for download")
    from app.services.week2_migration import import_week2, stage_week2, verify_staging

    if args.action == "download":
        if not args.account_url:
            parser.error("--account-url is required for download")
        from azure.identity import DefaultAzureCredential, InteractiveBrowserCredential
        from azure.storage.blob import BlobServiceClient
        from app.services.week2_migration import validate_account_url

        account = validate_account_url(args.account_url)
        credential = (InteractiveBrowserCredential() if args.browser_login else
                      DefaultAzureCredential(exclude_interactive_browser_credential=True))
        with credential:
            with BlobServiceClient(account_url=account, credential=credential) as client:
                manifest = stage_week2(client.get_container_client(args.container), args.staging, account)
        result = {"status": "staged", "files": len(manifest["files"])}
    elif args.action == "verify":
        manifest, _ = verify_staging(args.staging)
        result = {"status": "staging_verified", "files": len(manifest["files"])}
    else:
        from app.core.config import get_settings
        from app.db.session import SessionLocal
        from app.services.object_store import MinioObjectStore

        with SessionLocal() as session:
            result = import_week2(args.staging, session, MinioObjectStore(), get_settings())
    if args.proof:
        with args.proof.open("x", encoding="utf-8") as output:
            json.dump(result, output, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
