// The Cognito logout sequence, kept free of the store so its order is testable.
//
// The app's own session lives in the browser's auth cookies, and their tokens
// are JWTs the platform checks without a server-side record. Leaving for the
// identity provider's sign-out alone ends the provider's session but leaves
// those cookies, so the browser stays signed in to the app until the tokens
// expire. So: clear the cookies, end the platform session, revoke the refresh
// token, and only then leave for the provider. A failed server call or
// revocation never blocks the sign-out.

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

export async function runCognitoLogout(steps: CognitoLogoutSteps): Promise<void> {
    steps.removeCookies();
    try {
        await steps.postLogout();
    } catch (error) {
        console.warn("Platform logout request failed", error);
    }
    try {
        await steps.revokeRefreshToken();
    } catch (error) {
        console.warn("Refresh token revocation failed", error);
    }
    await steps.signoutRedirect();
}
