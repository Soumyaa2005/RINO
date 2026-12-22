/** @type {import('next').NextConfig} */
const exporting = process.env.NEXT_OUTPUT === "export";

const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // Development and `next start` keep the Node server (and the /api proxy).
  // The production Docker image sets NEXT_OUTPUT=export so Nginx can serve the build.
  ...(exporting
    ? { output: "export", trailingSlash: true, images: { unoptimized: true } }
    : { output: "standalone" }),
};

export default nextConfig;
