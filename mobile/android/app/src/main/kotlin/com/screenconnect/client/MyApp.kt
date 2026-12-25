package com.screenconnect.client

import android.app.Application

/** Holds application context and starts background-safe orientation monitoring. */
class MyApp : Application() {
    companion object {
        lateinit var appContext: MyApp
            private set
    }

    override fun onCreate() {
        super.onCreate()
        appContext = this
        OrientationMonitor.start(this)
    }
}
