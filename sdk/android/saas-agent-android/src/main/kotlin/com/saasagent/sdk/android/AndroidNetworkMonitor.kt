package com.saasagent.sdk.android

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import com.saasagent.sdk.runtime.NetworkMonitor
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.Closeable
import java.util.concurrent.ConcurrentHashMap

/**
 * Observes Android connectivity transitions (`Wi-Fi <-> 5G`, airplane mode recovery)
 * so [com.saasagent.sdk.runtime.ResilientRunController] can trigger immediate SSE reconnects.
 */
class AndroidNetworkMonitor(context: Context) : NetworkMonitor, Closeable {
    private val connectivityManager =
        context.applicationContext.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager

    private val validatedNetworks = ConcurrentHashMap.newKeySet<Network>()
    private val _isOnline = MutableStateFlow(checkCurrentConnectivity())
    override val isOnline: StateFlow<Boolean> = _isOnline.asStateFlow()

    private val callback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            validatedNetworks.add(network)
            _isOnline.value = true
        }

        override fun onCapabilitiesChanged(network: Network, capabilities: NetworkCapabilities) {
            val hasInternet = capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            if (hasInternet) {
                validatedNetworks.add(network)
            } else {
                validatedNetworks.remove(network)
            }
            _isOnline.value = validatedNetworks.isNotEmpty()
        }

        override fun onLost(network: Network) {
            validatedNetworks.remove(network)
            _isOnline.value = validatedNetworks.isNotEmpty() || checkCurrentConnectivity()
        }
    }

    init {
        runCatching { connectivityManager.registerDefaultNetworkCallback(callback) }
    }

    private fun checkCurrentConnectivity(): Boolean {
        val active = connectivityManager.activeNetwork ?: return false
        val caps = connectivityManager.getNetworkCapabilities(active) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    override fun close() {
        runCatching { connectivityManager.unregisterNetworkCallback(callback) }
        validatedNetworks.clear()
    }
}
