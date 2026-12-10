// Client for the offline local-AI utility endpoints (backend/app/routers/local_ai.py).
import { API, apiJson } from '../lib/api';

export type ModelHealth = {
  ready: boolean;
  components: Record<string, { available: boolean; detail?: string; model?: string }>;
};

export async function checkLocalAI(deep = false): Promise<ModelHealth> {
  const response = await fetch(`${API}/api/models/health?deep=${deep}`);
  if (!response.ok) throw new Error('Unable to reach the local model health check.');
  return response.json();
}

export function translateText(token: string, text: string, target_language: string, source_language = 'auto') {
  return apiJson<{ translation: string; engine: string; warnings: string[] }>('/api/local-ai/translate', token, {
    method: 'POST',
    body: JSON.stringify({ text, source_language, target_language }),
  });
}

export function detectLanguage(token: string, text: string) {
  return apiJson<{ language: string; name: string }>('/api/local-ai/detect-language', token, {
    method: 'POST',
    body: JSON.stringify({ text }),
  });
}

export function retrievePassages(token: string, question: string, session_id: number, top_k = 6) {
  return apiJson<{ passages: Array<{ filename: string; page: number | null; text: string; score: number }> }>(
    '/api/local-ai/retrieve',
    token,
    { method: 'POST', body: JSON.stringify({ question, session_id, top_k }) }
  );
}
