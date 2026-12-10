import { useState, type FormEvent } from "react";
import { ApiError } from "../lib/api";
import { useAuth } from "../lib/auth";

export function LoginPage() {
  const { signIn } = useAuth();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(undefined);
    try {
      await signIn(username.trim(), password);
    } catch (err) {
      setError(err instanceof ApiError && err.status === 401 ? "Incorrect username or password." : (err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-paper px-4">
      <form onSubmit={submit} className="w-full max-w-[360px] rounded-md border border-line bg-surface p-6" aria-label="Sign in">
        <h1 className="text-[22px] font-semibold">Sign in</h1>
        <p className="mt-1 text-[13px] text-ink-2">Failure Intelligence requires an account. Ask an administrator to create one.</p>
        <label className="mt-5 block text-[13px] text-ink-2">
          Username
          <input autoComplete="username" required value={username} onChange={(e) => setUsername(e.target.value)}
            className="mt-1 block w-full rounded border border-line bg-surface px-2 py-1.5 text-ink" />
        </label>
        <label className="mt-3 block text-[13px] text-ink-2">
          Password
          <input type="password" autoComplete="current-password" required value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="mt-1 block w-full rounded border border-line bg-surface px-2 py-1.5 text-ink" />
        </label>
        {error && <p role="alert" className="mt-3 text-[13px] text-fault">{error}</p>}
        <button type="submit" disabled={busy || !username.trim() || !password}
          className="mt-5 w-full rounded bg-ink px-3 py-2 text-[14px] font-medium text-white disabled:opacity-50">
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
