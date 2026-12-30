import type { AuthSessionState } from "./authStore";

export const SUPERADMIN_ONLY_RESOURCES = new Set<string>([
  "media-admin",
  "platform-gateways",
  "platform-cors",
  "platform-users",
]);

export type SessionAccessView = Pick<AuthSessionState, "mode" | "platformUser">;

export function isPlatformSuperadmin(session: SessionAccessView): boolean {
  return session.mode === "platform" && session.platformUser?.role === "superadmin";
}

export function hasPlatformAdminAccess(session: SessionAccessView): boolean {
  return isPlatformSuperadmin(session);
}

export function filterResourcesForSession<
  T extends { name: string; meta?: Record<string, unknown> },
>(resources: readonly T[], session: SessionAccessView): T[] {
  if (hasPlatformAdminAccess(session)) {
    return [...resources];
  }
  return resources
    .filter((item) => !SUPERADMIN_ONLY_RESOURCES.has(item.name))
    .map((item) => {
      if (item.name === "group_platform") {
        return {
          ...item,
          meta: {
            ...item.meta,
            label: "计费与用量",
          },
        };
      }
      return item;
    });
}
