"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";

import { useAuthStore } from "@/store/authStore";

/**
 * Guards every /dashboard/teacher/** route. DashboardLayout already guarantees
 * a hydrated, logged-in user; this only keeps students out of teacher pages.
 */
export default function TeacherLayout({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const user = useAuthStore((s) => s.user);

  useEffect(() => {
    if (user && user.role !== "teacher") {
      router.replace("/dashboard/student");
    }
  }, [user, router]);

  if (!user || user.role !== "teacher") return null;
  return <>{children}</>;
}
