import re
from statistics import mean
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import Settings, settings
from app.middleware.error_handler import ExtractionException


SCHEMAS: Dict[str, Dict[str, Any]] = {
    "health_claim_form": {
        "anchors": ["claimant / patient details", "personal details of employee", "claim details"],
        "fields": {
            "employee_name": {"labels": ["name of the employee / individual", "name of employee / proposer"], "type": "name", "required": True},
            "employee_email": {"labels": ["e-mail address of the employee/individual", "email address"], "type": "email"},
            "employee_mobile": {"labels": ["mobile number"], "type": "phone"},
            "pan": {"labels": ["permanent account number (pan)", "pan"], "type": "pan"},
            "patient_name": {"labels": ["name of the patient", "claimant name"], "type": "name", "required": True},
            "patient_date_of_birth": {"labels": ["date of birth of claimant"], "type": "date"},
            "residential_address": {"labels": ["residential address"], "type": "address"},
            "claimed_amount": {"labels": ["total claimed amount"], "type": "currency"},
            "diagnosis": {"labels": ["diagnosis"], "type": "string"},
            "admission_date": {"labels": ["admission date"], "type": "date"},
            "discharge_date": {"labels": ["discharge date"], "type": "date"},
            "treating_doctor": {"labels": ["name of treating doctor"], "type": "name"},
            "treating_doctor_mobile": {"labels": ["mobile no. of treating doctor"], "type": "phone"},
            "family_physician": {"labels": ["name of family physician"], "type": "name"},
            "family_physician_mobile": {"labels": ["mobile no. of family physician"], "type": "phone"},
        },
    },
    "health_proposal_form": {
        "anchors": ["proposal form for health total", "proposer details", "details of persons to be insured"],
        "fields": {
            "proposer_name": {"labels": ["proposer details", "name"], "type": "name", "required": True},
            "permanent_address": {"labels": ["permanent address and other details"], "type": "address"},
            "state": {"labels": ["state"], "type": "string"},
            "pin_code": {"labels": ["pin code"], "type": "pin"},
            "mobile": {"labels": ["mobile no", "mobile no*"], "type": "phone"},
            "email": {"labels": ["email id", "email"], "type": "email"},
            "occupation": {"labels": ["occupation"], "type": "string"},
        },
    },
    "motor_claim_form": {
        "anchors": ["motor claim form", "claim form", "vehicle"],
        "fields": {
            "insured_name": {"labels": ["name of insured", "insured name"], "type": "name", "required": True},
            "policy_number": {"labels": ["policy no", "policy number"], "type": "identifier"},
            "claim_number": {"labels": ["claim no", "claim number"], "type": "identifier"},
            "mobile": {"labels": ["mobile no", "mobile number"], "type": "phone"},
            "email": {"labels": ["email", "e-mail"], "type": "email"},
            "vehicle_registration": {"labels": ["registration no", "vehicle registration"], "type": "identifier"},
        },
    },
}


class ExtractionService:
    def __init__(self, config: Settings = settings):
        self.settings = config

    async def extract_data(self, ocr_results: List[Dict[str, Any]], filename: str = "") -> Dict[str, Any]:
        try:
            document_type = self.classify(ocr_results)
            schema = SCHEMAS.get(document_type)
            warnings: List[str] = []
            if schema:
                fields = {name: self._extract_field(ocr_results, spec) for name, spec in schema["fields"].items()}
            else:
                fields = self._generic_fields(ocr_results)
                warnings.append("unsupported_template")
            confidences = [field["confidence"] for field in fields.values() if field["value"] is not None]
            summary = round(mean(confidences), 4) if confidences else 0.0
            review = any(field["review_required"] for field in fields.values()) or not fields
            if not confidences:
                warnings.append("no_fields_extracted")
                review = True
            return {
                "schema_version": "1.0",
                "document_type": document_type,
                "confidence_summary": summary,
                "review_required": review,
                "fields": fields,
                "tables": [],
                "warnings": warnings,
            }
        except ExtractionException:
            raise
        except Exception as exc:
            raise ExtractionException(f"Structured field extraction failed: {exc}") from exc

    def classify(self, blocks: List[Dict[str, Any]]) -> str:
        text = " ".join(block["text"].lower() for block in blocks)
        scores = {
            name: sum(1 for anchor in schema["anchors"] if anchor in text)
            for name, schema in SCHEMAS.items()
        }
        winner = max(scores, key=scores.get)
        return winner if scores[winner] >= 1 else "generic_form"

    def _extract_field(self, blocks: List[Dict[str, Any]], spec: Dict[str, Any]) -> Dict[str, Any]:
        candidates: List[Tuple[str, Dict[str, Any], float, bool]] = []
        for label_block in blocks:
            label_text = label_block["text"].strip()
            label_lower = label_text.lower()
            for label in spec["labels"]:
                position = label_lower.find(label.lower())
                if position < 0:
                    continue
                remainder = re.sub(r"^[\s:.\-–]+", "", label_text[position + len(label):]).strip()
                if remainder:
                    candidates.append((remainder, label_block, 1.0, True))
                label_box = label_block["bounding_box"]
                for value_block in blocks:
                    if value_block is label_block or value_block["page"] != label_block["page"]:
                        continue
                    value_text = value_block["text"].strip()
                    if any(alias.lower() in value_text.lower() for alias in spec["labels"]):
                        continue
                    value_box = value_block["bounding_box"]
                    vertical_delta = abs(value_box["y"] - label_box["y"])
                    right_gap = value_box["x"] - (label_box["x"] + label_box["width"])
                    below_gap = value_box["y"] - (label_box["y"] + label_box["height"])
                    same_row = vertical_delta <= max(label_box["height"], value_box["height"]) * 1.2 and -10 <= right_gap <= 500
                    below = -40 <= value_box["x"] - label_box["x"] <= 200 and 0 <= below_gap <= 120
                    if same_row or below:
                        distance_score = max(0.2, 1 - max(right_gap, below_gap, 0) / 600)
                        candidates.append((value_text, value_block, distance_score, False))
        best = None
        for raw, block, spatial, same_block in candidates:
            normalized, valid = self._normalize(raw, spec["type"])
            if not normalized:
                continue
            confidence = (
                block["confidence"] * 0.5
                + spatial * 0.25
                + (1.0 if valid else 0.25) * 0.25
            )
            if same_block:
                confidence += 0.03
            confidence = round(min(confidence, 1.0), 4)
            if best is None or confidence > best["confidence"]:
                best = self._field(normalized, raw, block, confidence, not valid)
        if best:
            return best
        return self._field(None, None, None, 0.0, bool(spec.get("required")), missing=True)

    def _generic_fields(self, blocks: List[Dict[str, Any]]) -> Dict[str, Any]:
        fields: Dict[str, Any] = {}
        for block in blocks:
            match = re.match(r"^\s*([A-Za-z][A-Za-z0-9 /()_.-]{1,50})\s*[:=-]\s*(.+?)\s*$", block["text"])
            if not match:
                continue
            key = re.sub(r"[^a-z0-9]+", "_", match.group(1).lower()).strip("_")
            value = match.group(2).strip()
            if not value or key in fields:
                continue
            fields[key] = self._field(value, block["text"], block, round(block["confidence"] * 0.8, 4), True)
        return fields

    def _normalize(self, value: str, field_type: str) -> Tuple[Optional[str], bool]:
        value = re.sub(r"\s+", " ", value).strip(" :;,_")
        value = re.split(
            r"\b(?:Enclosure Check List|Discharge Date|First prescription|Copy of proposer|Aadhar Card No)\b",
            value,
            maxsplit=1,
            flags=re.I,
        )[0].strip(" ,:;")
        patterns = {
            "email": r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$",
            "phone": r"^\+?[\d ()-]{8,18}$",
            "pan": r"^[A-Z]{5,6}[0-9]{4}[A-Z]$",
            "pin": r"^\d{6}$",
            "date": r"^(?:\d{1,2}[/.-]){2}\d{2,4}$",
            "currency": r"^(?:Rs\.?|₹|\$)?\s*[\d,]+(?:\.\d{1,2})?$",
            "identifier": r"^[A-Za-z0-9/_-]{3,}$",
        }
        if field_type in patterns:
            pattern = patterns[field_type]
            search_pattern = pattern[1:-1] if pattern.startswith("^") and pattern.endswith("$") else pattern
            match = re.search(search_pattern, value, re.I)
            if match:
                value = match.group(0).strip()
        if field_type == "email":
            value = value.lower()
        if field_type == "phone":
            value = re.sub(r"\D", "", value)
        if field_type == "pin":
            value = re.sub(r"\D", "", value)[:6]
        if field_type == "name":
            value = value.strip(" .,:;")
        valid = bool(re.match(patterns[field_type], value, re.I)) if field_type in patterns else len(value) >= 2
        return value or None, valid

    def _field(self, value, raw, block, confidence: float, invalid: bool, missing: bool = False) -> Dict[str, Any]:
        review = invalid or (not missing and confidence < self.settings.review_confidence)
        return {
            "value": value,
            "normalized_value": value,
            "confidence": confidence,
            "bounding_box": block["bounding_box"] if block else None,
            "page": block["page"] if block else None,
            "raw_text": raw,
            "source_engine": block.get("source_engine") if block else None,
            "review_required": review,
        }
