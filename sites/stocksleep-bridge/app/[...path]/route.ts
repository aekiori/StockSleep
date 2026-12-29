import { env } from "cloudflare:workers";
import { createRelayHandler } from "../../lib/relay";

export const dynamic = "force-dynamic";

const handler = createRelayHandler(env);
export const GET = handler;
export const POST = handler;
export const PUT = handler;
