const API_BASE =
  import.meta.env.VITE_API_URL || "http://localhost:8000";

export async function checkLocalAI() {
  const response = await fetch(
    `${API_BASE}/api/local-ai/health`
  );

  if (!response.ok) {
    throw new Error("Unable to connect to local AI");
  }

  return response.json();
}

export async function summarizeDocument(text: string) {
  const response = await fetch(
    `${API_BASE}/api/local-ai/summarize`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ text }),
    }
  );

  if (!response.ok) {
    throw new Error("Summarization failed");
  }

  return response.json();
}

export async function askDocument(
  text: string,
  question: string
) {
  const response = await fetch(
    `${API_BASE}/api/local-ai/ask`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        text,
        question,
        top_k: 4,
      }),
    }
  );

  if (!response.ok) {
    throw new Error("Document question failed");
  }

  return response.json();
}

export async function translateTanglish(
  text: string,
  source_language = "English",
  target_language = "Tanglish"
) {
  const response = await fetch(
    `${API_BASE}/api/local-ai/translate-tanglish`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        text,
        source_language,
        target_language,
      }),
    }
  );

  if (!response.ok) {
    throw new Error("Translation failed");
  }

  return response.json();
}