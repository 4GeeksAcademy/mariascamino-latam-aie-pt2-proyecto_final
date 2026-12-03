import { execSync } from "node:child_process";
import type { NextConfig } from "next";

/** Short SHA of the commit being built: telemetry `appVersion` / `app_release`. */
function gitSha(): string {
  try {
    return execSync("git rev-parse --short HEAD", { stdio: ["ignore", "pipe", "ignore"] }).toString().trim();
  } catch {
    return ""; // no git (e.g. Docker build context): telemetry reports an unknown release
  }
}

// The browser calls /api/* on the backoffice itself; the Next.js server forwards it to the
// FastAPI container using the Docker service name (API_INTERNAL_URL, e.g. http://api:8000).
// This way no connection URL uses localhost inside the Docker network.
const API_INTERNAL_URL = process.env.API_INTERNAL_URL ?? "http://api:8000";

const nextConfig: NextConfig = {
  env: {
    NEXT_PUBLIC_APP_VERSION: process.env.NEXT_PUBLIC_APP_VERSION || gitSha(),
  },
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API_INTERNAL_URL}/:path*` }];
  },
};

export default nextConfig;
