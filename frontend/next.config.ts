import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  turbopack: {
    root: __dirname,
  },
  async redirects() {
    return [
      // The teacher course pages used to live under /dashboard/course/**.
      // They now live only under /dashboard/teacher/courses/**; keep old
      // bookmarks and links working.
      {
        source: "/dashboard/course/:path*",
        destination: "/dashboard/teacher/courses/:path*",
        permanent: false,
      },
      // There is no separate "assignment detail" screen for teachers: the
      // submissions page is the assignment's home.
      {
        source: "/dashboard/teacher/courses/:courseId/assignment/:assignmentId",
        destination:
          "/dashboard/teacher/courses/:courseId/assignment/:assignmentId/submissions",
        permanent: false,
      },
    ];
  },
};

export default nextConfig;
