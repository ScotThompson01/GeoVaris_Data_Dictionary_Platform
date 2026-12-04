import { NextRequest, NextResponse } from "next/server";

import { backendFetch } from "../../../../../../lib/backend";
import { isProjectQualityScores } from "../../../../../../lib/quality-scores";

export const runtime = "nodejs";

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

type Context = {
  params: Promise<{ projectId: string }>;
};

function errorResponse(message: string, status: number) {
  return NextResponse.json(
    { error: message },
    {
      status,
      headers: { "Cache-Control": "no-store" },
    },
  );
}

export async function GET(
  request: NextRequest,
  context: Context,
) {
  const token = request.cookies.get("geovaris_session")?.value;

  if (!token) {
    return errorResponse("Authentication required.", 401);
  }

  const { projectId } = await context.params;

  if (!UUID_PATTERN.test(projectId)) {
    return errorResponse("A valid project ID is required.", 400);
  }

  let response: Response;

  try {
    response = await backendFetch(
      `/api/v1/projects/${encodeURIComponent(projectId)}/quality-scores`,
      {
        method: "GET",
        cache: "no-store",
        headers: { Authorization: `Bearer ${token}` },
      },
    );
  } catch {
    return errorResponse("Data service is unavailable.", 503);
  }

  if (response.status === 401) {
    return errorResponse("Authentication required.", 401);
  }

  if (response.status === 403 || response.status === 404) {
    return errorResponse("Project unavailable.", response.status);
  }

  if (response.status === 409) {
    return errorResponse(
      "Quality measurement evidence requires review.",
      409,
    );
  }

  if (!response.ok) {
    return errorResponse("Quality scores are unavailable.", 502);
  }

  try {
    const result: unknown = await response.json();

    if (!isProjectQualityScores(result, projectId)) {
      return errorResponse("Invalid scoring response.", 502);
    }

    return NextResponse.json(result, {
      headers: { "Cache-Control": "no-store" },
    });
  } catch {
    return errorResponse("Invalid scoring response.", 502);
  }
}
