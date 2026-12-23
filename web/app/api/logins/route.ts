import { NextRequest, NextResponse } from "next/server";

import { auth } from "@/auth";
import { getLoginEventsPage } from "@/lib/api";
import { parseLimit } from "@/lib/pagination";
import { isAdminEmail } from "@/lib/viewer";

export async function GET(request: NextRequest) {
  const session = await auth();
  const email = session?.user?.email?.toLowerCase();
  if (!email) {
    return NextResponse.json({ detail: "not signed in" }, { status: 401 });
  }
  if (!isAdminEmail(email)) {
    return NextResponse.json({ detail: "forbidden" }, { status: 403 });
  }

  const { searchParams } = request.nextUrl;
  const cursor = searchParams.get("cursor");
  const limit = parseLimit(searchParams.get("limit"), 50);

  try {
    return NextResponse.json(await getLoginEventsPage({ limit, cursor }));
  } catch (err) {
    return NextResponse.json(
      { detail: err instanceof Error ? err.message : "unknown error" },
      { status: 500 }
    );
  }
}
