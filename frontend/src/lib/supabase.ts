import { createClient } from '@supabase/supabase-js';

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL?.trim();
const supabasePublishableKey = import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY?.trim();
// Offline mode (default): never contact Supabase; use the backend's local JWT accounts.
const offlineMode = (import.meta.env.VITE_OFFLINE_MODE ?? 'true').trim().toLowerCase() !== 'false';

// A missing public configuration keeps the existing custom-JWT sign-in path
// available during staged rollout.
export const supabase = !offlineMode && supabaseUrl && supabasePublishableKey
  ? createClient(supabaseUrl, supabasePublishableKey)
  : null;
