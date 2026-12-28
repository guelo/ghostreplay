export type SharedUserRole = 'due' | 'stable' | 'empty' | 'imported'

/**
 * A test that plays a real game into the seeded review position spends that
 * target, so each such test has a role of its own. A second test needing one
 * gets a new role here and in backend/scripts/seed_e2e_data.py; it must not
 * borrow an existing one. See g-e2e-seed-isolation.
 */
export type ReviewUserRole = 'srsReview' | 'mobileReview'

export type SeedUserRole = SharedUserRole | ReviewUserRole

type SeedUser = {
  username: string
  password: string
}

const valueOrDefault = (key: string, fallback: string): string =>
  process.env[key] ?? fallback

const sharedUsers: Record<SharedUserRole, SeedUser> = {
  due: {
    username: valueOrDefault('E2E_DUE_USERNAME', 'e2e_due_user'),
    password: valueOrDefault('E2E_DUE_PASSWORD', 'e2e-pass-123'),
  },
  stable: {
    username: valueOrDefault('E2E_STABLE_USERNAME', 'e2e_stable_user'),
    password: valueOrDefault('E2E_STABLE_PASSWORD', 'e2e-pass-123'),
  },
  empty: {
    username: valueOrDefault('E2E_EMPTY_USERNAME', 'e2e_empty_user'),
    password: valueOrDefault('E2E_EMPTY_PASSWORD', 'e2e-pass-123'),
  },
  imported: {
    username: valueOrDefault('E2E_IMPORTED_USERNAME', 'e2e_imported_user'),
    password: valueOrDefault('E2E_IMPORTED_PASSWORD', 'e2e-pass-123'),
  },
}

const reviewUsernamePrefixes: Record<ReviewUserRole, string> = {
  srsReview: 'e2e_srs_review',
  mobileReview: 'e2e_mobile_review',
}

/**
 * Accounts seeded per review role. Each repeat reserves one per attempt it could
 * make, which under CI is three, so nine covers `CI=1 --repeat-each=3`.
 */
const REVIEW_ATTEMPTS = 9

const isReviewRole = (role: SeedUserRole): role is ReviewUserRole =>
  role in reviewUsernamePrefixes

/**
 * The account for a role. `attempt` numbers the test's runs within one Playwright
 * run (retries and --repeat-each alike) from 0; review roles get a fresh account
 * for each, because the previous attempt may have spent its target.
 *
 * It starts at 0 again when a test is rerun in UI mode, where the servers and
 * database outlive the run, so a rerun there gets an account that may already be
 * spent. Restart UI mode to reseed.
 */
export const seedUserFor = (role: SeedUserRole, attempt: number): SeedUser => {
  if (!isReviewRole(role)) return sharedUsers[role]
  if (attempt >= REVIEW_ATTEMPTS) {
    throw new Error(
      `No unspent ${role} account for attempt ${attempt + 1}: only ` +
        `${REVIEW_ATTEMPTS} are seeded. Raise REVIEW_ATTEMPTS here and in ` +
        'backend/scripts/seed_e2e_data.py.',
    )
  }
  return {
    username: `${reviewUsernamePrefixes[role]}_${attempt + 1}`,
    password: 'e2e-pass-123',
  }
}
