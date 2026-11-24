// Copyright 2026 Marcus Neves
// SPDX-License-Identifier: Apache-2.0

import HealthKit
import Testing
@testable import iOS_Health_Sync_App

struct MockHealthStore: HealthStoreProtocol {
    var requestedReadTypes: Set<HKObjectType> = []
    var authorizationStatusMap: [HKObjectType: HKAuthorizationStatus] = [:]
    var authorizationRequestStatus: HKAuthorizationRequestStatus = .shouldRequest
    var sampleQueryHandler: (@Sendable (HKSampleType, NSPredicate, Int, [NSSortDescriptor]) -> ([HKSample]?, Error?))?

    func requestAuthorization(toShare typesToShare: Set<HKSampleType>?, read typesToRead: Set<HKObjectType>?, completion: @escaping @Sendable (Bool, Error?) -> Void) {
        completion(true, nil)
    }

    func authorizationStatus(for type: HKObjectType) -> HKAuthorizationStatus {
        authorizationStatusMap[type] ?? .notDetermined
    }

    func getRequestStatusForAuthorization(toShare typesToShare: Set<HKSampleType>, read typesToRead: Set<HKObjectType>, completion: @escaping @Sendable (HKAuthorizationRequestStatus, Error?) -> Void) {
        completion(authorizationRequestStatus, nil)
    }

    func executeSampleQuery(sampleType: HKSampleType, predicate: NSPredicate, limit: Int, sortDescriptors: [NSSortDescriptor], completion: @escaping @Sendable ([HKSample]?, Error?) -> Void) {
        let (samples, error) = sampleQueryHandler?(sampleType, predicate, limit, sortDescriptors) ?? ([], nil)
        completion(samples, error)
    }
}

@Test
func healthSampleMapperMapsQuantitySample() {
    let quantityType = HKQuantityType(.stepCount)
    let quantity = HKQuantity(unit: .count(), doubleValue: 42)
    let start = Date().addingTimeInterval(-60)
    let end = Date()
    let sample = HKQuantitySample(type: quantityType, quantity: quantity, start: start, end: end)
    let dto = HealthSampleMapper.mapSample(sample, requestedType: .steps)
    #expect(dto?.value == 42)
    #expect(dto?.unit == "count")
}

@Test
func healthKitServiceReturnsOkWithEmptyResultsWhenNoData() async {
    // NOTE: For READ-only permissions, we cannot check if authorization was granted.
    // Apple hides this for privacy reasons. We just try to fetch - if no permission
    // or no data, we get empty results. This is the correct Apple-recommended behavior.
    let service = HealthKitService(store: MockHealthStore())
    let response = await service.fetchSamples(types: [.steps], startDate: Date().addingTimeInterval(-3600), endDate: Date(), limit: 1000, offset: 0)
    #expect(response.status == .ok)
    #expect(response.samples.isEmpty)
    #expect(response.returnedCount == 0)
    #expect(response.message == nil)
    #expect(!response.hasMore)
}

@Test(arguments: [[HealthDataType.steps], [.steps, .sleepDeep]])
func healthKitServiceReturnsErrorWithoutPartialSamples(types: [HealthDataType]) async {
    let start = Date(timeIntervalSince1970: 1_700_000_000)
    let end = start.addingTimeInterval(3600)
    let sample = HKQuantitySample(type: HKQuantityType(.stepCount), quantity: HKQuantity(unit: .count(), doubleValue: 42), start: start, end: end)
    let queryError = NSError(domain: "SyntheticQueryError", code: 1, userInfo: [NSLocalizedDescriptionKey: "Synthetic private error detail"])
    let store = MockHealthStore(sampleQueryHandler: { sampleType, _, _, _ in
        if types.count > 1, sampleType == HKQuantityType(.stepCount) {
            return ([sample], nil)
        }
        return ([sample], queryError)
    })
    let response = await HealthKitService(store: store).fetchSamples(types: types, startDate: start, endDate: end, limit: 1, offset: 0)
    #expect(response.status == .error)
    #expect(response.samples.isEmpty)
    #expect(response.message == "Failed to query health data.")
    #expect(!response.hasMore)
    #expect(response.returnedCount == 0)
}

@Test(arguments: [
    (HealthDataType.sleepInBed, HKCategoryValueSleepAnalysis.inBed),
    (.sleepAsleep, .asleepUnspecified),
    (.sleepAwake, .awake),
    (.sleepREM, .asleepREM),
    (.sleepCore, .asleepCore),
    (.sleepDeep, .asleepDeep)
])
func healthKitServiceFiltersSleepStageBeforeLimit(type: HealthDataType, stage: HKCategoryValueSleepAnalysis) async {
    let start = Date(timeIntervalSince1970: 1_700_000_000)
    let end = start.addingTimeInterval(3600)
    let sampleType = HKCategoryType(.sleepAnalysis)
    let otherStage: HKCategoryValueSleepAnalysis = stage == .awake ? .inBed : .awake
    let samples = (0..<6).map { index in
        let date = end.addingTimeInterval(-Double(index + 1) * 60)
        return HKCategorySample(type: sampleType, value: (index < 3 ? otherStage : stage).rawValue, start: date, end: date.addingTimeInterval(30))
    }
    let store = MockHealthStore(sampleQueryHandler: { queriedType, predicate, limit, sortDescriptors in
        let datePredicate = HKQuery.predicateForSamples(withStart: start, end: end, options: .strictStartDate)
        let stagePredicate = HKQuery.predicateForCategorySamples(with: .equalTo, value: stage.rawValue)
        let expectedPredicate = NSCompoundPredicate(andPredicateWithSubpredicates: [datePredicate, stagePredicate])
        #expect(queriedType == sampleType)
        #expect(predicate == expectedPredicate)
        #expect(sortDescriptors == [NSSortDescriptor(key: HKSampleSortIdentifierStartDate, ascending: false)])
        #expect(limit == 3 || limit == 4)
        let hasStagePredicate = (predicate as? NSCompoundPredicate)?.subpredicates.contains { ($0 as? NSPredicate) == stagePredicate } == true
        let filtered = hasStagePredicate ? samples.filter { $0.value == stage.rawValue } : samples
        return (Array(filtered.prefix(limit)), nil)
    })
    let service = HealthKitService(store: store)
    let response = await service.fetchSamples(types: [type], startDate: start, endDate: end, limit: 1, offset: 1)
    #expect(response.status == .ok)
    #expect(response.samples.map(\.id) == [samples[4].uuid])
    #expect(response.samples.first?.type == type.rawValue)
    #expect(response.hasMore)
    #expect(response.returnedCount == 1)

    let lastPage = await service.fetchSamples(types: [type], startDate: start, endDate: end, limit: 1, offset: 2)
    #expect(lastPage.status == .ok)
    #expect(lastPage.samples.map(\.id) == [samples[5].uuid])
    #expect(!lastPage.hasMore)
    #expect(lastPage.returnedCount == 1)
    #expect(HealthSampleMapper.mapSample(samples[0], requestedType: type) == nil)
}

@Test
func healthKitServiceDoesNotFilterSleepAnalysisByStage() async {
    let start = Date(timeIntervalSince1970: 1_700_000_000)
    let end = start.addingTimeInterval(3600)
    let stages: [HKCategoryValueSleepAnalysis] = [.inBed, .asleepUnspecified, .awake, .asleepREM, .asleepCore, .asleepDeep]
    let samples = stages.enumerated().map { index, stage in
        let date = end.addingTimeInterval(-Double(index + 1) * 60)
        return HKCategorySample(type: HKCategoryType(.sleepAnalysis), value: stage.rawValue, start: date, end: date.addingTimeInterval(30))
    }
    let store = MockHealthStore(sampleQueryHandler: { sampleType, predicate, limit, _ in
        let datePredicate = HKQuery.predicateForSamples(withStart: start, end: end, options: .strictStartDate)
        #expect(sampleType == HKCategoryType(.sleepAnalysis))
        #expect(predicate == datePredicate)
        #expect(limit == 7)
        return (Array(samples.prefix(limit)), nil)
    })
    let response = await HealthKitService(store: store).fetchSamples(types: [.sleepAnalysis], startDate: start, endDate: end, limit: 6, offset: 0)
    #expect(response.status == .ok)
    #expect(response.samples.map(\.id) == samples.map(\.uuid))
    #expect(response.samples.map(\.value) == stages.map { Double($0.rawValue) })
    #expect(!response.hasMore)
    #expect(response.returnedCount == 6)
}

@Test(arguments: [(0, 0), (-1, 0), (1, -1), (1, Int.max)])
func healthKitServiceRejectsInvalidPagination(limit: Int, offset: Int) async {
    let store = MockHealthStore(sampleQueryHandler: { _, _, _, _ in
        Issue.record("无效分页参数不应执行查询")
        return ([], nil)
    })
    let response = await HealthKitService(store: store).fetchSamples(types: [.steps], startDate: Date(timeIntervalSince1970: 0), endDate: Date(timeIntervalSince1970: 3600), limit: limit, offset: offset)
    #expect(response.status == .error)
    #expect(response.samples.isEmpty)
    #expect(response.message == "Invalid pagination parameters.")
    #expect(!response.hasMore)
    #expect(response.returnedCount == 0)
}

@Test
func appInfoPlistUsesApplicationBundlePackageType() throws {
    let testsDirURL = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    let plistURL = testsDirURL
        .deletingLastPathComponent()
        .appendingPathComponent("Config")
        .appendingPathComponent("Info.plist")

    let plistData = try Data(contentsOf: plistURL)
    let plistObject = try PropertyListSerialization.propertyList(from: plistData, format: nil)
    let plist = try #require(plistObject as? [String: Any], "Info.plist must decode into a dictionary")

    #expect(plist["CFBundlePackageType"] as? String == "APPL")
}
