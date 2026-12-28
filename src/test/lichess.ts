import { AUTH_STORAGE_KEYS } from '../contexts/authStorage'

/** An unsigned token of this user, valid for five days. */
export const makeToken = (userId: number, label = ''): string =>
  `h.${btoa(
    JSON.stringify({
      sub: String(userId),
      username: `user_${userId}`,
      is_anonymous: false,
      exp: Math.round(Date.now() / 1000) + 5 * 24 * 3600,
      label,
    }),
  )}.s`

export const signInAs = (userId: number, label = ''): string => {
  const token = makeToken(userId, label)
  localStorage.setItem(AUTH_STORAGE_KEYS.token, token)
  return token
}

export const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status })

/** Made-up games; the client reads nothing of them but the id. */
export const lichessGames = (count: number, prefix = 'game') =>
  Array.from({ length: count }, (_, index) => ({
    id: `${prefix}${String(index).padStart(4, '0')}`,
    moves: 'e4 e5',
  }))

export const ndjson = (games: unknown[]): string =>
  games.map((game) => `${JSON.stringify(game)}\n`).join('')

export type ImportRequest = {
  method: string
  token: string | undefined
  body: { username: string; games: { id: string }[]; final: boolean } | null
}

/** What the server answers when it can save every game. */
export const allImported = (body: NonNullable<ImportRequest['body']>, rating = 1540) => ({
  results: body.games.map((game) => ({
    external_id: game.id,
    status: 'imported',
    reason: null,
    session_id: null,
    target: 'new',
  })),
  rating: body.final ? { rating, is_provisional: false, games_played: 30 } : null,
})
