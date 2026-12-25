package com.screenconnect.client

import android.app.Application

/** Holds the application context (injector needs it without an Activity). */
class MyApp : Application() {
    companion object {
        lateinit var appContext: MyApp
            private set
    }

    override fun onCreate() {
        super.onCreate()
        appContext = this
    }
}