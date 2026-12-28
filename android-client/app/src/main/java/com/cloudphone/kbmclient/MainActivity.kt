package com.cloudphone.kbmclient

import android.content.Intent
import android.os.Bundle
import android.widget.ArrayAdapter
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.cloudphone.kbmclient.databinding.ActivityMainBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.Locale
import java.util.concurrent.TimeUnit

class MainActivity : AppCompatActivity() {

    companion object {
        private const val PREFS_NAME = "kbm_client_prefs"
        private const val KEY_SERVER_URL = "server_url"
        private const val KEY_MOUSE_SENS = "mouse_sens"
        private const val KEY_PRESET_IDX = "preset_idx"
        private const val KEY_PROFILE = "profile"

        const val EXTRA_HTTP_URL = "extra_http_url"
        const val EXTRA_WS_URL = "extra_ws_url"
        const val EXTRA_TOKEN = "extra_token"
        const val EXTRA_PRESET_MAX_SIZE = "extra_preset_max_size"
        const val EXTRA_PRESET_FPS = "extra_preset_fps"
        const val EXTRA_PRESET_BITRATE = "extra_preset_bitrate"
        const val EXTRA_MOUSE_SENS = "extra_mouse_sens"
        const val EXTRA_PROFILE = "extra_profile"
        const val EXTRA_PROFILE_MODE = "extra_profile_mode"
    }

    private lateinit var binding: ActivityMainBinding
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(6, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    private val profiles = mutableListOf(
        ProfileEntry("silver-palace", "Silver Palace", true)
    )
    private lateinit var profileAdapter: ArrayAdapter<ProfileEntry>

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        val prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)

        // Video presets
        val presetAdapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            BridgeConfig.PRESETS
        )
        binding.spinnerPreset.adapter = presetAdapter
        val savedPresetIdx = prefs.getInt(KEY_PRESET_IDX, 0)
            .coerceIn(0, BridgeConfig.PRESETS.lastIndex)
        binding.spinnerPreset.setSelection(savedPresetIdx)

        // Profiles spinner
        profileAdapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            profiles
        )
        binding.spinnerProfile.adapter = profileAdapter

        // Saved URL & mouse sensitivity
        binding.inputServerUrl.setText(prefs.getString(KEY_SERVER_URL, ""))
        val savedSens = prefs.getFloat(KEY_MOUSE_SENS, 1.0f).coerceIn(0.2f, 3.0f)
        binding.sliderMouseSens.value = savedSens
        updateSensLabel(savedSens)

        binding.sliderMouseSens.addOnChangeListener { _, value, _ ->
            updateSensLabel(value)
        }

        binding.btnRefreshProfiles.setOnClickListener {
            fetchProfiles()
        }

        binding.btnConnect.setOnClickListener {
            connectToServer()
        }

        // Auto-fetch profiles silently if URL already contains a token
        if (!binding.inputServerUrl.text.isNullOrBlank()) {
            fetchProfiles()
        }
    }

    private fun updateSensLabel(value: Float) {
        binding.tvMouseSensValue.text = String.format(Locale.US, "%.2fx", value)
    }

    private fun fetchProfiles() {
        val raw = binding.inputServerUrl.text?.toString().orEmpty()
        val parsed = BridgeConfig.parseServerUrl(raw)
        if (parsed == null || parsed.second.isEmpty()) {
            binding.tvStatus.text = "Paste a full URL containing ?token=XXXXXX first."
            return
        }
        val (httpBase, token) = parsed
        val url = "$httpBase/profiles?token=${android.net.Uri.encode(token)}"
        binding.tvStatus.text = "Loading profiles..."

        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                try {
                    val req = Request.Builder().url(url).build()
                    httpClient.newCall(req).execute().use { resp ->
                        if (!resp.isSuccessful) {
                            return@withContext Result.failure<List<ProfileEntry>>(
                                IllegalStateException("HTTP ${resp.code}")
                            )
                        }
                        val body = resp.body?.string().orEmpty()
                        val json = JSONObject(body)
                        val arr = json.optJSONArray("profiles")
                        val list = mutableListOf<ProfileEntry>()
                        if (arr != null) {
                            for (i in 0 until arr.length()) {
                                val obj = arr.getJSONObject(i)
                                list.add(
                                    ProfileEntry(
                                        name = obj.optString("name"),
                                        game = obj.optString("game"),
                                        active = obj.optBoolean("active", false),
                                        mode = obj.optString("mode", "game"),
                                    )
                                )
                            }
                        }
                        Result.success(list)
                    }
                } catch (t: Throwable) {
                    Result.failure(t)
                }
            }

            result.onSuccess { list ->
                if (list.isNotEmpty()) {
                    profiles.clear()
                    profiles.addAll(list)
                    profileAdapter.notifyDataSetChanged()
                    val activeIdx = list.indexOfFirst { it.active }.takeIf { it >= 0 } ?: 0
                    binding.spinnerProfile.setSelection(activeIdx)
                    binding.tvStatus.text = "Loaded ${list.size} profiles."
                } else {
                    binding.tvStatus.text = "No profiles returned by server."
                }
            }.onFailure { err ->
                binding.tvStatus.text = "Failed to load profiles: ${err.message}"
            }
        }
    }

    private fun connectToServer() {
        val raw = binding.inputServerUrl.text?.toString().orEmpty()
        val parsed = BridgeConfig.parseServerUrl(raw)
        if (parsed == null) {
            binding.tvStatus.text = "Enter a valid server URL (e.g. https://xxxx.trycloudflare.com/?token=XXXXXX)."
            return
        }
        val (httpBase, token) = parsed
        if (token.isEmpty()) {
            binding.tvStatus.text = "Missing ?token=XXXXXX parameter in the URL."
            return
        }
        val presetIdx = binding.spinnerPreset.selectedItemPosition.coerceIn(0, BridgeConfig.PRESETS.lastIndex)
        val preset = BridgeConfig.PRESETS[presetIdx]
        val sens = binding.sliderMouseSens.value
        val selectedEntry = binding.spinnerProfile.selectedItem as? ProfileEntry
        val selectedProfile = selectedEntry?.name ?: "silver-palace"
        val selectedMode = selectedEntry?.mode ?: "game"

        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit()
            .putString(KEY_SERVER_URL, raw.trim())
            .putFloat(KEY_MOUSE_SENS, sens)
            .putInt(KEY_PRESET_IDX, presetIdx)
            .putString(KEY_PROFILE, selectedProfile)
            .apply()

        binding.tvStatus.text = ""
        val intent = Intent(this, StreamActivity::class.java).apply {
            putExtra(EXTRA_HTTP_URL, httpBase)
            putExtra(EXTRA_WS_URL, BridgeConfig.toWsBase(httpBase))
            putExtra(EXTRA_TOKEN, token)
            putExtra(EXTRA_PRESET_MAX_SIZE, preset.maxSize)
            putExtra(EXTRA_PRESET_FPS, preset.fps)
            putExtra(EXTRA_PRESET_BITRATE, preset.bitrate)
            putExtra(EXTRA_MOUSE_SENS, sens)
            putExtra(EXTRA_PROFILE, selectedProfile)
            putExtra(EXTRA_PROFILE_MODE, selectedMode)
        }
        startActivity(intent)
    }
}
