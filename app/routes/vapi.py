"""
Vapi "function" tool webhook.

Vapi function tools POST one envelope to the tool's Server URL:
    {"message": {"type": "tool-calls",
                 "toolCallList": [{"id": "...", "function": {"name": "...", "arguments": {...}}}]}}
and expect back:
    {"results": [{"toolCallId": "...", "result": "<string>"}]}

This route unwraps each call, runs the matching patient endpoint logic, and
returns the result as a JSON string the LLM can read.
"""
import json
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas import PatientCreate, PatientUpdate
from app.routes import patients as patient_routes

router = APIRouter(prefix="/vapi", tags=["Vapi"])


def _clean_args(raw: Any) -> Dict[str, Any]:
    """Arguments may arrive as a dict or a JSON string; drop empty/None values."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            raw = {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if v is not None and v != ""}


def _validation_message(err: ValidationError) -> str:
    parts = []
    for e in err.errors():
        field = ".".join(str(loc) for loc in e.get("loc", []))
        parts.append(f"{field}: {e.get('msg', 'invalid')}" if field else e.get("msg", "invalid"))
    return "Validation failed: " + "; ".join(parts)


def _run_tool(name: str, args: Dict[str, Any], db: Session) -> Dict[str, Any]:
    """Execute one tool call and return a {data, error} envelope."""
    try:
        if name == "check_existing_patient":
            phone = args.get("phone_number")
            if not phone:
                return {"data": None, "error": "phone_number is required."}
            resp = patient_routes.check_existing_patient(phone_number=str(phone), db=db)
            if resp.data is None:
                return {"data": None, "error": None, "message": "No existing patient with this phone number."}

        elif name == "create_patient":
            resp = patient_routes.create_patient(patient_in=PatientCreate(**args), db=db)

        elif name == "update_patient":
            patient_id = args.pop("patient_id", None)
            if not patient_id:
                return {"data": None, "error": "patient_id is required."}
            resp = patient_routes.update_patient(
                patient_id=str(patient_id), patient_in=PatientUpdate(**args), db=db
            )

        else:
            return {"data": None, "error": f"Unknown tool '{name}'."}

        return resp.model_dump(mode="json")

    except ValidationError as err:
        return {"data": None, "error": _validation_message(err)}
    except HTTPException as err:
        return {"data": None, "error": str(err.detail)}
    except Exception as err:  # keep the call alive; tell the agent what went wrong
        db.rollback()
        return {"data": None, "error": f"Server error: {err}"}


@router.post("/tools")
async def vapi_tool_calls(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    message = body.get("message", {}) if isinstance(body, dict) else {}

    tool_calls = message.get("toolCallList") or message.get("toolCalls") or []
    if not tool_calls:
        # Older payload shape: toolWithToolCallList[].toolCall
        tool_calls = [t.get("toolCall", {}) for t in message.get("toolWithToolCallList", [])]

    results = []
    for call in tool_calls:
        fn = call.get("function", {}) or {}
        name = fn.get("name") or call.get("name", "")
        args = _clean_args(fn.get("arguments", call.get("arguments", {})))
        outcome = _run_tool(name, args, db)
        patient_routes.log_call_activity(f"VAPI_TOOL_{name}", {"args": args, "error": outcome.get("error")})
        results.append({"toolCallId": call.get("id"), "result": json.dumps(outcome, default=str)})

    return {"results": results}
