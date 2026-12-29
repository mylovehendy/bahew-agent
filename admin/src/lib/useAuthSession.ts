import { useEffect, useState } from "react";
import { authStore, type AuthSessionState } from "../lib/authStore";

export function useAuthSession(): AuthSessionState {
  const [session, setSession] = useState<AuthSessionState>(() => authStore.getState());

  useEffect(() => {
    return authStore.subscribe(setSession);
  }, []);

  return session;
}
