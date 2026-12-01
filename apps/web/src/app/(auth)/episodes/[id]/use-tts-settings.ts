import { useEffect, useState, type Dispatch, type SetStateAction } from "react"
import { PREMIUM_VOICE_PROVIDERS, providerAllowed, type BillingOverview, type PlansResponse } from "@/lib/plans"
import { showSuccessToast } from "@/lib/toast"
import { buildTtsConfig, createTtsConfig, putEpisodeTtsConfig } from "./episode-api"
import type { TTSConfig } from "./types"

// ElevenLabs ships with empty voice-ID defaults, so a saved config is only
// usable once the user provides real voice IDs (#221). Other providers have
// working defaults and need no extra input.
function isTtsConfigValid(name: string, provider: string, voice1Id: string, voice2Id: string) {
  if (name.trim() === "") return false
  return provider !== "elevenlabs" || (voice1Id.trim() !== "" && voice2Id.trim() !== "")
}

interface UseTtsSettingsArgs {
  episodeId: string
  setTtsConfigs: Dispatch<SetStateAction<TTSConfig[]>>
  selectedTtsConfigId: string
  setSelectedTtsConfigId: (id: string) => void
  loadEpisode: () => Promise<void>
}

/** State and actions behind the TTS Settings dialog. */
export function useTtsSettings({
  episodeId,
  setTtsConfigs,
  selectedTtsConfigId,
  setSelectedTtsConfigId,
  loadEpisode,
}: UseTtsSettingsArgs) {
  const [showTTSDialog, setShowTTSDialog] = useState(false)
  const [newTtsProvider, setNewTtsProvider] = useState<string>("openai")
  const [newTtsName, setNewTtsName] = useState<string>("")
  const [newTtsVoice1Id, setNewTtsVoice1Id] = useState<string>("")
  const [newTtsVoice2Id, setNewTtsVoice2Id] = useState<string>("")
  const [savingTts, setSavingTts] = useState(false)
  const [planOverview, setPlanOverview] = useState<BillingOverview | null>(null)
  const [premiumMultiplier, setPremiumMultiplier] = useState<number | null>(null)

  // Which voices the plan includes, read when the dialog opens so a plan
  // change elsewhere shows up. The server enforces it at generation; this only
  // keeps the dialog from offering a voice the plan will refuse.
  useEffect(() => {
    if (!showTTSDialog) return
    let cancelled = false
    void (async () => {
      try {
        const [overviewRes, plansRes] = await Promise.all([
          fetch("/api/proxy/billing/subscription"),
          fetch("/api/proxy/billing/plans"),
        ])
        const overview = overviewRes.ok ? ((await overviewRes.json()) as BillingOverview) : null
        const multiplier = plansRes.ok
          ? ((await plansRes.json()) as Partial<PlansResponse>).premium_minute_multiplier
          : undefined
        // Checked after the bodies are read: a dialog closed and reopened
        // meanwhile has started a newer read, and this one must not land on it.
        if (cancelled) return
        // A failed read clears the last plan seen rather than keeping its
        // limits: the plan may have changed since, and the server still checks.
        setPlanOverview(overview)
        if (typeof multiplier === "number") setPremiumMultiplier(multiplier)
      } catch {
        // Leave the dialog unrestricted; generation still checks the plan.
        if (!cancelled) setPlanOverview(null)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [showTTSDialog])

  const premiumVoicesAllowed = PREMIUM_VOICE_PROVIDERS.every((p) => providerAllowed(planOverview, p))
  // A premium voice picked before the plan loaded stays picked, with the
  // plan note showing, but can't be saved: swapping it for another voice
  // would silently drop the voice IDs the user typed.
  const provider = newTtsProvider
  const premiumBlocked = !premiumVoicesAllowed && PREMIUM_VOICE_PROVIDERS.includes(provider)

  const canSave = !premiumBlocked && isTtsConfigValid(newTtsName, provider, newTtsVoice1Id, newTtsVoice2Id)

  const saveTTSConfig = async () => {
    if (!canSave) return
    setSavingTts(true)
    try {
      const config = buildTtsConfig(provider, newTtsVoice1Id, newTtsVoice2Id)
      const newConfig = await createTtsConfig(newTtsName, provider, config)
      if (!newConfig) return
      setTtsConfigs((prev) => [...prev, newConfig])
      setSelectedTtsConfigId(newConfig.id)
      setNewTtsName("")
      setNewTtsVoice1Id("")
      setNewTtsVoice2Id("")
      showSuccessToast("TTS configuration saved")
    } finally {
      setSavingTts(false)
    }
  }

  const applyTTSConfig = async () => {
    if (!(await putEpisodeTtsConfig(episodeId, selectedTtsConfigId))) return
    showSuccessToast("TTS settings applied")
    await loadEpisode()
    setShowTTSDialog(false)
  }

  return {
    showTTSDialog,
    setShowTTSDialog,
    newTtsProvider: provider,
    setNewTtsProvider,
    newTtsName,
    setNewTtsName,
    newTtsVoice1Id,
    setNewTtsVoice1Id,
    newTtsVoice2Id,
    setNewTtsVoice2Id,
    savingTts,
    canSave,
    premiumVoicesAllowed,
    premiumMultiplier,
    saveTTSConfig,
    applyTTSConfig,
  }
}
