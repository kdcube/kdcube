// The Cognito logout sequence, kept free of the store so its order is testable.
//
// The app's own session lives in the browser's auth cookies, and their tokens
// are JWTs the platform checks without a server-side record. Leaving for the
// identity provider's sign-out alone ends the provider's session but leaves
// those cookies, so the browser stays signed in to the app until the tokens
// expire. So: clear the cookies, end the platform session, revoke the refresh
// token, and only then leave for the provider. A failed or slow server call or
// revocation never blocks or delays the sign-out: each is bounded.

// How long the platform logout and the revocation may each take before the
// sign-out goes on without them.
export const LOGOUT_STEP_TIMEOUT_MS = 3000;

export interface CognitoLogoutSteps {
    // Expire the app's auth cookies, with the attributes they were set with.
    removeCookies: () => void;
    // POST the platform logout (it expires the server-side cookies too).
    postLogout: () => Promise<void>;
    // Revoke the refresh token at the provider, when one is held.
    revokeRefreshToken: () => Promise<void>;
    // Leave for the provider's sign-out.
    signoutRedirect: () => Promise<void>;
}

export interface CognitoLogoutOptions {
    // Per-step bound for postLogout and revokeRefreshToken; LOGOUT_STEP_TIMEOUT_MS by default.
    stepTimeoutMs?: number;
}

async function bounded(step: () => Promise<void>, timeoutMs: number, label: string): Promise<void> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`${label} took longer than ${timeoutMs} ms`)), timeoutMs);
    });
    try {
        await Promise.race([Promise.resolve().then(step), timeout]);
    } catch (error) {
        console.warn(`${label} did not complete; signing out anyway`, error);
    } finally {
        clearTimeout(timer);
    }
}

export async function runCognitoLogout(steps: CognitoLogoutSteps, options: CognitoLogoutOptions = {}): Promise<void> {
    const timeoutMs = options.stepTimeoutMs ?? LOGOUT_STEP_TIMEOUT_MS;
    steps.removeCookies();
    await bounded(steps.postLogout, timeoutMs, "Platform logout request");
    await bounded(steps.revokeRefreshToken, timeoutMs, "Refresh token revocation");
    await steps.signoutRedirect();
}
