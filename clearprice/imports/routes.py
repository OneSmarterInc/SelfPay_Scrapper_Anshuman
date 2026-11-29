"""Token-protected local document endpoints, registered by the application shell."""

import asyncio
import csv
import hashlib
import io
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from clearprice.directory.exports import MIME, workbook
from clearprice.imports.formats import HEADERS
from clearprice.imports.service import PROVIDERS, original_path, prepare, proposals, retain


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(max_length=20)
    provider_approved: bool = Field(strict=True)
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=14_000_000)
    source_url: str = Field(max_length=2000)
    document_date: str = Field(max_length=10)
    approval_reference: str = Field(min_length=1, max_length=500)
    facility_scope: str = Field(min_length=1, max_length=500)
    record_id: str = Field(default="", max_length=200)


def router(repository, jobs, persist, data_dir):
    routes = APIRouter(prefix="/api/provider-imports")
    lock = asyncio.Lock()

    @routes.get("/providers")
    def providers():
        return {"providers": [{"id": key, **value} for key, value in PROVIDERS.items()]}

    @routes.get("/template.{format}")
    def template(format: str):
        if format == "xlsx":
            raw, mime = (
                workbook([("Evidence", HEADERS, [], [16, 45, 16, 12, 16, 25, 12, 45, 60], {})]),
                MIME,
            )
        elif format == "csv":
            output = io.StringIO(newline="")
            csv.writer(output).writerow(HEADERS)
            raw, mime = output.getvalue(), "text/csv"
        elif format == "json":
            raw, mime = (
                json.dumps([{k: ("price" if k == "kind" else "") for k in HEADERS}], indent=2),
                "application/json",
            )
        else:
            raise HTTPException(404, "Template not found")
        return Response(
            raw,
            media_type=mime,
            headers={
                "Content-Disposition": f'attachment; filename="provider-evidence-template.{format}"'
            },
        )

    @routes.post("")
    async def upload(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 14_500_000:
                raise HTTPException(413, "Upload request exceeds 10 MB file limit.")
        try:
            payload = Upload.model_validate_json(bytes(raw))
        except ValidationError:
            raise HTTPException(
                400,
                "Invalid upload fields. Select a supported file and complete the source, date, scope and approval details.",
            ) from None
        async with lock:
            try:

                def process():
                    store = repository()
                    records = store.directory()["records"]
                    job, content = prepare(payload.model_dump(), records)
                    old = jobs().get(job["id"])
                    if old:
                        retain(data_dir(), old, content)
                        return {"id": old["id"], "duplicate": True}
                    items = proposals(job, records)
                    job["proposal_count"] = len(items)
                    path = retain(data_dir(), job, content)
                    try:
                        persist(job)
                    except Exception:
                        path.unlink(missing_ok=True)
                        raise
                    jobs()[job["id"]] = job
                    try:
                        store.add_proposals(items)
                    except Exception as exc:
                        job["enrichment_status"] = "failed"
                        job["warnings"].append(
                            "Review proposals could not be saved; use Prepare updates to retry: "
                            + str(exc)
                        )
                        persist(job)
                    return {"id": job["id"], "duplicate": False}

                return await asyncio.to_thread(process)
            except (ValueError, KeyError, UnicodeError, IndexError) as exc:
                raise HTTPException(400, str(exc)) from None
            except Exception as exc:
                from xml.etree.ElementTree import ParseError
                from zipfile import BadZipFile

                from pypdf.errors import PdfReadError

                if isinstance(exc, (PdfReadError, BadZipFile, ParseError)):
                    raise HTTPException(
                        400,
                        "Invalid or damaged source file; provide a text PDF or a valid export template.",
                    ) from None
                raise

    @routes.get("/{key}/file")
    def original(key: str):
        job = jobs().get(key)
        if not job or job.get("provider") != "document":
            raise HTTPException(404, "Imported document not found")
        path = original_path(data_dir(), job)
        if not path.is_file():
            raise HTTPException(404, "Original file is unavailable; reimport the approved source")
        if (
            path.stat().st_size != job["document_import"]["bytes"]
            or hashlib.sha256(path.read_bytes()).hexdigest() != job["document_import"]["sha256"]
        ):
            raise HTTPException(
                409,
                "Retained source integrity check failed. Reimport the original approved file to restore it; reviews will be preserved.",
            )
        return FileResponse(
            path, filename=job["document_import"]["name"], media_type="application/octet-stream"
        )

    return routes
