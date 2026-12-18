import logging
import time
import requests

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated

from api.model_dir.AI_Query import AIQueryHistory
from user.model_dir.model_Feature import Feature
from api.utils.permissions import HasFeatureAccess, WithinUsageLimit
from api.utils.serializer_dir.AI_Query import AIQuerySerializer
from api.utils.ai_service_client import call_ai_service
from user.model_dir.model_FeatureUsageLog import FeatureUsageLog
from PDB.model_dir.isin_records import isin_records
from api.utils.ai_chat_tools import route_question

logger = logging.getLogger(__name__)

# Row order and labels for the calculator result matrix (keys are the API's `summary` fields).
CALC_MATRIX_ROWS = [
    ("Clean Price", "clean_price"),
    ("Principal", "principal"),
    ("Accrued Int. (per 100)", "accrued_int_top"),
    ("Accrued Int. (Rs)", "accrued_int_bottom"),
    ("Dirty Price", "dirty_price"),
    ("TC", "total_consideration"),
    ("XIRR", "xirr"),
]

def map_isin_to_did(rows, columns):
    """
    Map ISIN values to DID using the PDB isin_records table.
    Adds a DID field to each dictionary row containing an ISIN.
    """

    if not isinstance(rows, list) or not rows:
        return rows

    if not isinstance(columns, list):
        return rows

    # Identify the ISIN column without case sensitivity.
    isin_column = next(
        (
            col for col in columns
            if isinstance(col, str)
            and col.strip().lower() in ("isin", "isin_code")
        ),
        None,
    )

    if not isin_column:
        logger.info("No ISIN column found. Skipping DID mapping.")
        return rows

    # Collect unique ISIN values from the returned rows.
    isins = {
        str(row.get(isin_column)).strip()
        for row in rows
        if isinstance(row, dict)
        and row.get(isin_column) is not None
        and str(row.get(isin_column)).strip()
    }

    if not isins:
        return rows

    try:
        # Fetch the mapping in one database query.
        mapping = dict(
            isin_records.objects.filter(
                isin__in=isins
            ).values_list("isin", "did")
        )

        # Add DID to each row.
        for row in rows:
            if not isinstance(row, dict):
                continue

            isin_value = row.get(isin_column)

            if isin_value is not None:
                isin_value = str(isin_value).strip()
                row["did"] = mapping.get(isin_value)

        # Add DID to the columns list if it is not already present.
        if not any(
            isinstance(col, str) and col.strip().lower() == "did"
            for col in columns
        ):
            columns.append("did")

        logger.info(
            "ISIN-to-DID mapping completed. ISIN count: %s, mapped count: %s",
            len(isins),
            sum(1 for isin in isins if isin in mapping),
        )

    except Exception:
        logger.exception("Failed to map ISIN values to DID")

        # Do not fail the AI query if mapping fails.
        # The returned rows will contain DID=None where applicable.
        for row in rows:
            if isinstance(row, dict):
                row.setdefault("did", None)

        if not any(
            isinstance(col, str) and col.strip().lower() == "did"
            for col in columns
        ):
            columns.append("did")

    return rows


class AIQueryAPIView(APIView):

    permission_classes = [
        IsAuthenticated,
        HasFeatureAccess,
        WithinUsageLimit,
    ]
    

    required_feature = "ai_query"

    def post(self, request):
        if not Feature.objects.filter(
            name="ai_query",
            is_active=True
        ).exists():
            return Response(
                {
                    "status": False,
                    "message": "AI Query feature is currently disabled."
                },
                status=status.HTTP_403_FORBIDDEN
            )


        serializer = AIQuerySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        question = serializer.validated_data["question"]

        start_time = time.perf_counter()

        try:
            outcome = call_ai_service(question, serializer.validated_data.get("forced_tool"))
            if outcome["tool"] == "calculate_bond":
                return self._calculator_response(request, question, outcome["result"], start_time)
            ai_response = outcome["result"]

        except requests.exceptions.RequestException as e:
            logger.exception("NL-SQL API Error")

            if hasattr(e, "response") and e.response is not None:
                logger.error("Status Code: %s", e.response.status_code)
                logger.error("Response Body: %s", e.response.text)


            execution_time = round(time.perf_counter() - start_time, 3)

            AIQueryHistory.objects.create(
                user=request.user,
                user_email=request.user.email,
                question=question,
                execution_status="FAILED",
                error_message=str(e),
                execution_time=execution_time,
            )

            logger.exception("NL-SQL API Error: %s", str(e))

            return Response(
                {
                    "status": False,
                    "message": "Unable to process your request at the moment."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
                
        # Validate AI response

        if ai_response.get("error"):
            execution_time = round(time.perf_counter() - start_time, 3)

            AIQueryHistory.objects.create(
                user=request.user,
                user_email=request.user.email,
                question=question,
                execution_status="FAILED",
                error_message=ai_response.get("error", "Invalid AI response"),
                execution_time=execution_time,
                api_response=ai_response,
            )

            return Response(
                {
                    "status": False,
                    "message": ai_response.get("error", "Unable to process your request.")
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        sql = ai_response.get("sql")

        if not sql:
            execution_time = round(time.perf_counter() - start_time, 3)

            AIQueryHistory.objects.create(
                user=request.user,
                user_email=request.user.email,
                question=question,
                execution_status="FAILED",
                error_message="SQL not returned by AI.",
                execution_time=execution_time,
                api_response=ai_response,
            )

            logger.error("SQL missing in AI response: %s", ai_response)

            return Response(
                {
                    "status": False,
                    "message": "Unable to process your request at the moment."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # Allow only read-only SQL

        rows = ai_response.get("rows", [])
        columns = ai_response.get("columns", [])

        if not isinstance(rows, list):
            rows = []

        if not isinstance(columns, list):
            columns = []

        # Map ISIN to DID before constructing the response.
        rows = map_isin_to_did(rows, columns)

        total_rows = ai_response.get("row_count", len(rows))

        execution_time = round(time.perf_counter() - start_time, 3)

        history = AIQueryHistory.objects.create(
            user=request.user,
            user_email=request.user.email,
            question=question,
            generated_sql=sql,
            execution_status="SUCCESS",
            error_message=ai_response.get("error"),
            total_rows=total_rows,
            execution_time=execution_time,
            ai_processing_time=ai_response.get("llm_time"),
            database_execution_time=ai_response.get("db_time"),
            validated=ai_response.get("validated", False),
            api_response=ai_response,
        )

        if hasattr(request, "feature_limit"):

                request.feature_limit.increment()

                FeatureUsageLog.record(
                    user=request.user,
                    feature=request.feature_limit.feature,
                    request=request,
                    metadata={
                        "question": question,
                    }
                )


        logger.info(
            "AI Query executed successfully by %s",
            request.user.email
        )

        return Response(
            {
                "status": True,
                "message": "Query executed successfully.",
                "history_id": history.id,
                "columns": columns,
                "rows": rows,
                "total_rows": total_rows,
                "execution_time": execution_time,
            },
            status=status.HTTP_200_OK
        )

    def _calculator_response(self, request, question, outcome, start_time):
        """Builds the response for a calculate_bond turn (see api/utils/ai_chat_tools.py).

        Response shape stays compatible with the existing frontend:
          - success: status=True and the 7-figure result matrix as columns/rows, so the existing
            table renders it. Extra fields: answer, calc, calc_result, calc_cashflows.
          - missing input / calculator error: status=False with `message` = the assistant's
            reply (e.g. "Please provide the amount ...") and empty columns/rows.
        """
        execution_time = round(time.perf_counter() - start_time, 3)
        summary = outcome.get("calc_result")
        success = bool(summary)
        answer = outcome.get("answer") or ""

        columns, rows = [], []
        if success:
            columns = ["metric", "value"]
            rows = [
                {"metric": label, "value": summary.get(key)}
                for label, key in CALC_MATRIX_ROWS
            ]

        # History row: generated_sql stays empty, so AI download replies "No SQL available"
        # for these rows. api_response never contains the merchant checksum.
        history = AIQueryHistory.objects.create(
            user=request.user,
            user_email=request.user.email,
            question=question,
            execution_status="SUCCESS" if success else "FAILED",
            error_message=None if success else (outcome.get("error") or answer),
            total_rows=len(rows),
            execution_time=execution_time,
            api_response={
                "tool": "calculate_bond",
                "calc": outcome.get("calc"),
                "status_code": outcome.get("status_code"),
                "response": outcome.get("api_response"),
                "answer": answer,
            },
        )

        # Usage is counted only for successful calculations, the same as successful SQL queries.
        if success and hasattr(request, "feature_limit"):
            request.feature_limit.increment()
            FeatureUsageLog.record(
                user=request.user,
                feature=request.feature_limit.feature,
                request=request,
                metadata={"question": question, "tool": "calculate_bond"},
            )

        logger.info(
            "AI Query calculate_bond by %s | success=%s", request.user.email, success
        )
        if not success:
            logger.warning(
                "AI Query calculate_bond failed | history_id=%s | status_code=%s "
                "| error=%s | calculator_response=%s",
                history.id,
                outcome.get("status_code"),
                outcome.get("error"),
                str(outcome.get("api_response"))[:2000],
            )

        return Response(
            {
                "status": success,
                "message": answer if answer else (
                    "Query executed successfully." if success
                    else "Unable to process your request."
                ),
                "response_type": "calculator",
                "history_id": history.id,
                "answer": answer,
                "columns": columns,
                "rows": rows,
                "total_rows": len(rows),
                "execution_time": execution_time,
                "calc": outcome.get("calc"),
                "calc_result": summary,
                "calc_cashflows": outcome.get("calc_cashflows"),
            },
            status=status.HTTP_200_OK
        )
                
