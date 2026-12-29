/**
 * End-user runtime token session & single-flight refresh rotation coordinator.
 *
 * Browser/mobile clients MUST only hold short-lived end-user JWT + refresh tokens
 * obtained from the host app backend (`/v1/apps/users/exchange-token`) or OIDC IdP —
 * never `sk-app-*` API keys.
 */

export interface TokenSession {
  access_token: string;
  refresh_token?: string | null;
  token_type?: string;
  expires_in?: number;
  expires_at_epoch_seconds?: number | null;
  user_id?: string | null;
  app_id?: string | null;
  scopes?: string[];
}

export function isTokenSessionExpiringSoon(
  session: TokenSession,
  nowEpochSeconds: number = Math.floor(Date.now() / 1000),
  leewaySeconds = 60,
): boolean {
  const exp = session.expires_at_epoch_seconds;
  if (exp === undefined || exp === null) {
    return false;
  }
  return nowEpochSeconds + leewaySeconds >= exp;
}

export interface TokenStore {
  getSession(): TokenSession | null | Promise<TokenSession | null>;
  saveSession(session: TokenSession): void | Promise<void>;
  clear(): void | Promise<void>;
}

export class InMemoryTokenStore implements TokenStore {
  private current: TokenSession | null;

  constructor(initial: TokenSession | null = null) {
    this.current = initial;
  }

  getSession(): TokenSession | null {
    return this.current;
  }

  saveSession(session: TokenSession): void {
    this.current = session;
  }

  clear(): void {
    this.current = null;
  }
}

/**
 * Optional headers & leeway for external OIDC JWT authentication (`X-App-Id` / `X-App-Slug`).
 */
export interface RuntimeAuthOptions {
  appId?: string;
  appSlug?: string;
  refreshLeewaySeconds?: number;
}

/**
 * Coordinates runtime JWT access and single-flight refresh rotation.
 *
 * `POST /v1/auth/refresh` performs refresh-token reuse detection on the server and
 * revokes the entire token family if the same refresh token is submitted concurrently.
 * `AuthCoordinator` serializes refreshes behind an in-flight Promise lock and compares
 * the failed token against the latest stored access token so concurrent 401 responses
 * share one refresh.
 */
export class AuthCoordinator {
  private readonly tokenStore: TokenStore;
  private readonly refresher: (refreshToken: string) => Promise<TokenSession>;
  private readonly options: RuntimeAuthOptions;
  private readonly clockEpochSeconds: () => number;
  private inFlightRefresh: Promise<string | null> | null = null;

  constructor(
    tokenStore: TokenStore,
    refresher: (refreshToken: string) => Promise<TokenSession>,
    options: RuntimeAuthOptions = {},
    clockEpochSeconds: () => number = () => Math.floor(Date.now() / 1000),
  ) {
    this.tokenStore = tokenStore;
    this.refresher = refresher;
    this.options = options;
    this.clockEpochSeconds = clockEpochSeconds;
  }

  private normalizeSession(session: TokenSession): TokenSession {
    if (
      (session.expires_at_epoch_seconds === undefined || session.expires_at_epoch_seconds === null) &&
      typeof session.expires_in === "number" &&
      session.expires_in > 0
    ) {
      return {
        ...session,
        expires_at_epoch_seconds: this.clockEpochSeconds() + session.expires_in,
      };
    }
    return session;
  }

  async currentAccessToken(): Promise<string | null> {
    const session = await this.tokenStore.getSession();
    if (!session) return null;
    const leeway = this.options.refreshLeewaySeconds ?? 60;
    if (!isTokenSessionExpiringSoon(session, this.clockEpochSeconds(), leeway)) {
      return session.access_token;
    }
    const rt = session.refresh_token;
    if (!rt) {
      return session.access_token;
    }
    return this.refreshWithSingleFlight(session.access_token, rt);
  }

  /**
   * Refreshes the session after a 401 response if another call has not already rotated it.
   * Returns the new access token, or null if no refresh token is available.
   */
  async refreshAfterUnauthorized(failedAccessToken: string | null): Promise<string | null> {
    const session = await this.tokenStore.getSession();
    if (!session) return null;
    const rt = session.refresh_token;
    if (!rt) return null;
    return this.refreshWithSingleFlight(failedAccessToken, rt);
  }

  private refreshWithSingleFlight(
    expectedCurrentAccessToken: string | null,
    explicitRefreshToken: string,
  ): Promise<string | null> {
    if (this.inFlightRefresh) {
      return this.inFlightRefresh.then(async (result) => {
        if (result) return result;
        const latest = await this.tokenStore.getSession();
        if (
          latest &&
          expectedCurrentAccessToken !== null &&
          latest.access_token !== expectedCurrentAccessToken &&
          !isTokenSessionExpiringSoon(
            latest,
            this.clockEpochSeconds(),
            this.options.refreshLeewaySeconds ?? 60,
          )
        ) {
          return latest.access_token;
        }
        return result;
      });
    }

    const run = async (): Promise<string | null> => {
      const latest = await this.tokenStore.getSession();
      if (!latest) return null;
      const leeway = this.options.refreshLeewaySeconds ?? 60;
      if (
        expectedCurrentAccessToken !== null &&
        latest.access_token !== expectedCurrentAccessToken &&
        !isTokenSessionExpiringSoon(latest, this.clockEpochSeconds(), leeway)
      ) {
        return latest.access_token;
      }
      const refreshToUse = latest.refresh_token ?? explicitRefreshToken;
      const rotated = await this.refresher(refreshToUse);
      const normalized = this.normalizeSession(rotated);
      await this.tokenStore.saveSession(normalized);
      return normalized.access_token;
    };

    const promise = run().finally(() => {
      if (this.inFlightRefresh === promise) {
        this.inFlightRefresh = null;
      }
    });
    this.inFlightRefresh = promise;
    return promise;
  }

  async setSession(session: TokenSession): Promise<void> {
    await this.tokenStore.saveSession(this.normalizeSession(session));
  }

  async getSession(): Promise<TokenSession | null> {
    return this.tokenStore.getSession();
  }

  async clearSession(): Promise<void> {
    await this.tokenStore.clear();
  }
}
