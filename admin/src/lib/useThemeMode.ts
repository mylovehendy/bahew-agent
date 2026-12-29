import { useEffect, useState } from "react";
import { themeStore, type ThemeMode } from "./themeStore";

export function useThemeMode(): ThemeMode {
  const [mode, setMode] = useState<ThemeMode>(() => themeStore.getMode());

  useEffect(() => {
    setMode(themeStore.getMode());
    return themeStore.subscribe(setMode);
  }, []);

  return mode;
}
