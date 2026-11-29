/**
 * The sign-in screen.
 *
 * Shown instead of the dashboard, not over it, so there is no moment where
 * monitoring data is on screen behind a login form.
 */

import { useState } from 'react'
import { api } from '../api'

interface Props {
  onSignedIn: () => void
}

export function Login({ onSignedIn }: Props) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault()
    setSubmitting(true)
    setError(null)
    try {
      await api.login(username, password)
      onSignedIn()
    } catch (err) {
      // The backend deliberately does not say which field was wrong, and this
      // does not guess: inventing "no such user" here would reintroduce the
      // account-enumeration hint the API avoids.
      setError(err instanceof Error ? err.message : 'Could not sign in.')
      setPassword('')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="login-shell">
      <form className="card login-card" onSubmit={handleSubmit}>
        <h1>APIWatch</h1>
        <p className="muted">Sign in to view monitoring.</p>

        <label htmlFor="username">Username</label>
        <input
          id="username"
          name="username"
          /* The browser needs these to offer a saved password. Without
             autoComplete the field is treated as unrelated to any stored
             credential. */
          autoComplete="username"
          value={username}
          onChange={(event) => setUsername(event.target.value)}
          required
          autoFocus
        />

        <label htmlFor="password">Password</label>
        <input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          required
        />

        {/* role="alert" so a screen reader announces the failure; a silently
            appearing message would leave a non-sighted user waiting. */}
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}

        <button className="primary" type="submit" disabled={submitting}>
          {submitting ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </div>
  )
}
