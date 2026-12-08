import Foundation
import Security

func fail(_ message: String, _ code: Int32 = 1) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

guard CommandLine.arguments.count == 4 else {
    fail("Usage: store_ds_token.swift <store|read|check> <service> <environment>")
}

let mode = CommandLine.arguments[1]
let service = CommandLine.arguments[2]
let environment = CommandLine.arguments[3]
guard ["store", "read", "check"].contains(mode) else {
    fail("Unsupported Keychain operation")
}
guard !service.isEmpty, !environment.isEmpty else {
    fail("Keychain service and environment are required")
}

let query: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: service,
    kSecAttrAccount as String: environment,
]

if mode == "store" {
    var status = SecItemCopyMatching(query as CFDictionary, nil)
    if status == errSecSuccess {
        fail("A credential already exists for this environment; refusing to overwrite", 3)
    }
    guard status == errSecItemNotFound else {
        fail("Keychain lookup failed (OSStatus \(status))")
    }

    var data = FileHandle.standardInput.readDataToEndOfFile()
    while data.last == 10 || data.last == 13 {
        data.removeLast()
    }
    guard !data.isEmpty else {
        fail("No Access Token received on standard input")
    }

    var item = query
    item[kSecValueData as String] = data
    item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
    status = SecItemAdd(item as CFDictionary, nil)
    if status == errSecDuplicateItem {
        fail("A credential already exists for this environment; refusing to overwrite", 3)
    }
    guard status == errSecSuccess else {
        fail("Keychain write failed (OSStatus \(status))")
    }
    print("stored")
} else if mode == "read" {
    var readQuery = query
    readQuery[kSecReturnData as String] = true
    readQuery[kSecMatchLimit as String] = kSecMatchLimitOne
    var result: CFTypeRef?
    let status = SecItemCopyMatching(readQuery as CFDictionary, &result)
    guard status == errSecSuccess, let data = result as? Data else {
        fail("No Keychain credential found for this environment")
    }
    FileHandle.standardOutput.write(data)
} else {
    let status = SecItemCopyMatching(query as CFDictionary, nil)
    if status == errSecSuccess {
        print("present")
    } else if status == errSecItemNotFound {
        print("missing")
    } else {
        fail("Keychain lookup failed (OSStatus \(status))")
    }
}
