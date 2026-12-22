/// Signed packets, where the shared vectors do not reach: what a plan gives an operator beyond the
/// fields a vector pins, the refusals that name the packet they refuse, and the two name builders.
///
/// The packets are the vectors' own, re-signed here with a key made for the test, so a change
/// reaches the rule it is about rather than stopping at a signature that no longer verifies.

#include <functional>
#include <map>
#include <memory>
#include <string>
#include <string_view>
#include <typeinfo>
#include <vector>

#include <gtest/gtest.h>

#include "sde/canonical.hpp"
#include "sde/errors.hpp"
#include "sde/model.hpp"
#include "sde/packets.hpp"
#include "sde/placement.hpp"
#include "support/signer.hpp"
#include "support/vectors.hpp"

namespace {

using sde::testing_support::read_json;
using sde::testing_support::Signer;
using sde::testing_support::vectors_root;

constexpr std::string_view kProject = "11111111111111111111111111111111";

struct Case {
  sde::Model model;
  sde::Json packet;
};

Case vector_case(std::string_view name) {
  const auto directory = vectors_root() / "migration" / std::string(name);
  return {sde::load_neutral_model(read_json(directory / "model.json")),
          read_json(directory / "plan.json")};
}

std::string refusal(const std::function<void()>& load) {
  try {
    load();
  } catch (const sde::MigrationRefused& error) {
    EXPECT_EQ(typeid(error), typeid(sde::MigrationRefused)) << error.what();
    return error.what();
  }
  ADD_FAILURE() << "the packet was accepted";
  return "";
}

const sde::Json& at(const sde::Json& document, std::initializer_list<std::string_view> path) {
  const sde::Json* value = &document;
  for (std::string_view step : path) value = value->find(step);
  return *value;
}

sde::Json& at(sde::Json& document, std::initializer_list<std::string_view> path) {
  sde::Json* value = &document;
  for (std::string_view step : path) value = value->find(step);
  return *value;
}

// ── Cutover ─────────────────────────────────────────────────────────────────────────────────────

class CutoverPacket : public ::testing::Test {
 protected:
  Signer signer{"the packets' unit tests"};
  Case base = vector_case("079-cutover-packet-authorizes-one-group");

  [[nodiscard]] sde::Json resigned(sde::Json packet) const {
    return signer.resigned(std::move(packet), {"before", "success", "abort"});
  }
  [[nodiscard]] sde::CutoverPlan load(const sde::Json& packet) const {
    return sde::load_cutover_plan(packet, base.model, std::string(kProject), signer.keys());
  }
};

TEST_F(CutoverPacket, LoadsWhatTheControlPlaneSigned) {
  const sde::CutoverPlan plan = load(resigned(base.packet));
  EXPECT_EQ(plan.verified_with(), "k");
  EXPECT_EQ(plan.protocol(), sde::CUTOVER_PROTOCOL);
  EXPECT_EQ(plan.group(), "Event");
  EXPECT_EQ(plan.pause_budget_ms(), 5000);
  EXPECT_EQ(plan.verification().group(), "Event");
  EXPECT_EQ(plan.source_epoch(), 1);
  EXPECT_EQ(plan.activation_epoch(), 3);
}

TEST_F(CutoverPacket, AnIntegralNumberIsAnIntegerHoweverItIsWritten) {
  // Section 7d: the signature and the fingerprint are over the integer, so `5000.0` is `5000`.
  const sde::Json packet = resigned(base.packet);
  sde::Json spelled = packet;
  spelled.set("pause_budget_ms", sde::Json::from_lexeme("5000.0"));
  const sde::CutoverPlan plan = load(spelled);
  EXPECT_EQ(plan.fingerprint(), load(packet).fingerprint());
  EXPECT_TRUE(plan.as_record().find("pause_budget_ms")->as_number().integer);
}

TEST_F(CutoverPacket, AnOutcomeIsSuccessOrAbort) {
  const sde::CutoverPlan plan = load(resigned(base.packet));
  EXPECT_EQ(plan.candidate_payload("success"),
            sde::canonical_bytes(at(plan.as_record(), {"success"})));
  EXPECT_NE(plan.candidate_payload("success"), plan.candidate_payload("abort"));
  EXPECT_EQ(refusal([&] { (void)plan.candidate_payload("rollback"); }),
            "cutover outcome must be success or abort");
}

TEST_F(CutoverPacket, StartsOnlyFromTheSignedMapItNames) {
  const sde::CutoverPlan plan = load(resigned(base.packet));
  plan.check_current(plan.before());
  EXPECT_EQ(refusal([&] { plan.check_current(plan.success()); }),
            "cutover plan does not name the current placement map");
  // The same map, unsigned: the client's own document is not the one this plan starts from.
  sde::LoadOptions options;
  options.model = &base.model;
  const sde::PlacementMap unsigned_map = sde::load_map(
      [&] {
        sde::Json document = at(plan.as_record(), {"before"});
        (void)document.erase("signature");
        return document;
      }(),
      options);
  EXPECT_EQ(refusal([&] { plan.check_current(unsigned_map); }),
            "cutover plan does not name the current placement map");
}

TEST_F(CutoverPacket, AMapOrEncodingRefusalInsideItIsTheCutovers) {
  sde::Json packet = resigned(base.packet);
  at(packet, {"verification"}).set("note", sde::Json::from_lexeme("1.5"));
  EXPECT_EQ(refusal([&] { (void)load(packet); }).rfind("cutover document refused: float at "
                                                       "$.verification.note",
                                                       0),
            0U);
  sde::Json wrong_model = base.packet;
  at(wrong_model, {"success"}).set("model_version", "0000000000000000");
  EXPECT_EQ(refusal([&] { (void)load(resigned(wrong_model)); })
                .rfind("cutover document refused: ", 0),
            0U);
}

// ── Staging ─────────────────────────────────────────────────────────────────────────────────────

class StagingPacket : public ::testing::Test {
 protected:
  Signer signer{"the packets' unit tests"};
  Case base = vector_case("099-staging-authorizes-one-fresh-copy");

  [[nodiscard]] sde::Json resigned(sde::Json packet) const {
    return signer.resigned(std::move(packet), {"current", "prepared"});
  }
  [[nodiscard]] sde::StagingPlan load(const sde::Json& packet) const {
    return sde::load_staging_plan(packet, base.model, std::string(kProject), signer.keys());
  }
};

TEST_F(StagingPacket, LoadsWhatTheControlPlaneSigned) {
  const sde::StagingPlan plan = load(resigned(base.packet));
  EXPECT_EQ(plan.verified_with(), "k");
  EXPECT_EQ(plan.protocol(), sde::STAGING_PROTOCOL);
  EXPECT_EQ(plan.prepared_payload(), sde::canonical_bytes(at(plan.as_record(), {"prepared"})));
  plan.check_current(plan.current());
  EXPECT_EQ(refusal([&] { plan.check_current(plan.prepared()); }),
            "staging authorization does not name the signed current map");
}

TEST_F(StagingPacket, ItsRefusalsNameAStaging) {
  // The reference's helpers shared with the cutover packet say "cutover" here; this library names
  // the packet it refuses (the third implementation's findings, implementing.md).
  sde::Json packet = resigned(base.packet);
  packet.set("stage_id", "STAGE");
  EXPECT_EQ(refusal([&] { (void)load(packet); }),
            "staging stage_id must be 32 lowercase hexadecimal digits");
  packet = resigned(base.packet);
  (void)at(packet, {"current"}).erase("signature");
  EXPECT_EQ(refusal([&] { (void)load(signer.signed_document(packet)); }),
            "staging signature must be an object");
  EXPECT_EQ(refusal([&] { (void)load(sde::Json::array()); }),
            "staging authorization must be an object");
}

TEST_F(StagingPacket, ItsCopyTakesTheNamesOfItsStage) {
  const sde::StagingPlan plan = load(resigned(base.packet));
  for (const auto& [entity, table] :
       plan.prepared().placement_of(plan.group()).derived.at(0).layout.tables) {
    EXPECT_EQ(table.rfind("sde_m_" + plan.stage_id() + "_", 0), 0U) << entity;
  }
}

// ── Index build ─────────────────────────────────────────────────────────────────────────────────

class IndexPacket : public ::testing::Test {
 protected:
  Signer signer{"the packets' unit tests"};

  [[nodiscard]] sde::IndexPlan load(const Case& base) const {
    return sde::load_index_plan(signer.resigned(base.packet, {"current", "prepared"}), base.model,
                                std::string(kProject), signer.keys());
  }
};

TEST_F(IndexPacket, GivesTheOperatorWholeDefinitions) {
  // A replacement: one index in force dropped, one added. The operator builds and drops from the
  // definitions, so they are the loaded maps' - every field, the method included when the map
  // leaves it to its default.
  const sde::IndexPlan plan = load(vector_case("181-index-change-replaces-an-index"));
  EXPECT_EQ(plan.protocol(), sde::INDEX_CHANGE_PROTOCOL);
  ASSERT_EQ(plan.added().size(), 1U);
  EXPECT_EQ(plan.added()[0].name, sde::index_build_name(plan.index_id(), 1));
  EXPECT_EQ(plan.added()[0].entity, "Event");
  EXPECT_EQ(plan.added()[0].columns, std::vector<std::string>{"at"});
  EXPECT_EQ(plan.added()[0].method, "btree");
  ASSERT_EQ(plan.removed().size(), 1U);
  EXPECT_EQ(plan.removed()[0].name, "event_name");
  EXPECT_EQ(plan.removed()[0].columns, std::vector<std::string>{"name"});
  plan.check_current(plan.current());
  EXPECT_EQ(refusal([&] { plan.check_current(plan.prepared()); }),
            "index build authorization does not name the signed current map");
}

TEST_F(IndexPacket, ABuildRemovesNothing) {
  const sde::IndexPlan plan = load(vector_case("143-index-build-adds-a-btree-in-place"));
  EXPECT_EQ(plan.protocol(), sde::INDEX_PROTOCOL);
  EXPECT_EQ(plan.added().size(), 1U);
  EXPECT_TRUE(plan.removed().empty());
}

// ── Names ───────────────────────────────────────────────────────────────────────────────────────

TEST(PacketNames, AStagedTableIsItsStageAndItsPosition) {
  const std::string stage(32, 'a');
  EXPECT_EQ(sde::staging_table_name(stage, 1), "sde_m_" + stage + "_000001");
  EXPECT_EQ(sde::staging_table_name(stage, 999999), "sde_m_" + stage + "_999999");
  for (const std::int64_t position : {std::int64_t{0}, std::int64_t{-1}, std::int64_t{1000000}}) {
    EXPECT_EQ(refusal([&] { (void)sde::staging_table_name(stage, position); }),
              "staging entity position must be an integer from 1 through 999999");
  }
  EXPECT_EQ(refusal([&] { (void)sde::staging_table_name(std::string(32, 'A'), 1); }),
            "staging stage_id must be 32 lowercase hexadecimal digits");
}

TEST(PacketNames, ABuiltIndexIsItsBuildAndItsPosition) {
  const std::string build(32, '6');
  EXPECT_EQ(sde::index_build_name(build, 12), "sde_i_" + build + "_000012");
  for (const std::int64_t position : {std::int64_t{0}, std::int64_t{1000000}}) {
    EXPECT_EQ(refusal([&] { (void)sde::index_build_name(build, position); }),
              "index build position must be an integer from 1 through 999999");
  }
  EXPECT_EQ(refusal([&] { (void)sde::index_build_name(std::string(31, '6'), 1); }),
            "index build index_id must be 32 lowercase hexadecimal digits");
}

TEST_F(CutoverPacket, ItsOwnRulesRefuseBeforeAnyKeyIsTried) {
  // Rules of the packet no cutover vector pins. The packet is signed again after each change, so
  // the refusal is the rule's and not the signature's.
  const auto refused = [&](const std::function<void(sde::Json&)>& edit) {
    sde::Json packet = resigned(base.packet);
    edit(packet);
    return refusal([&] { (void)load(signer.signed_document(packet)); });
  };
  EXPECT_EQ(refused([](sde::Json& p) { p.set("kind", "sde-stage"); }),
            "unsupported cutover document kind");
  EXPECT_EQ(refused([](sde::Json& p) { p.set("group", ""); }),
            "cutover group must be a nonempty string");
  EXPECT_EQ(refused([](sde::Json& p) { p.set("group", 7); }),
            "cutover group must be a nonempty string");
  EXPECT_EQ(refused([](sde::Json& p) {
              p.set("pause_budget_ms", sde::Json::from_lexeme("9007199254740992"));
            }),
            "cutover pause_budget_ms must be a positive safe integer");
}

TEST_F(CutoverPacket, ASignatureBlockIsExactlyItsFieldsAndItsCanonicalText) {
  // The block is outside what is signed, so a member added to it or another spelling of the same
  // 64 bytes would still verify. Both are refused as the block's own defect.
  const sde::Json packet = resigned(base.packet);
  sde::Json noted = packet;
  noted.find("signature")->set("note", "added after signing");
  EXPECT_EQ(refusal([&] { (void)load(noted); }),
            "cutover signatures have missing or unknown fields");

  // 64 bytes are 88 characters ending in "==", and the character before the padding carries four
  // bits nothing reads: set one, and the text still decodes to the bytes that were signed.
  constexpr std::string_view kAlphabet =
      "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  sde::Json respelled = packet;
  std::string value = respelled.find("signature")->find("value")->as_string();
  ASSERT_EQ(value.size(), 88U);
  const std::size_t digit = kAlphabet.find(value[85]);
  ASSERT_EQ(digit % 16, 0U) << "a canonical encoder leaves the unused bits zero";
  value[85] = kAlphabet[digit + 1];
  const std::string& signed_value = packet.find("signature")->find("value")->as_string();
  ASSERT_EQ(sde::detail::base64_decode_as_python(value),
            sde::detail::base64_decode_as_python(signed_value));
  respelled.find("signature")->set("value", value);
  EXPECT_EQ(refusal([&] { (void)load(respelled); }),
            "cutover signatures must use ed25519 or es256 and canonical base64");
}

/// A candidate map rewritten to contract 3: no project, no generation. It loads as a map, and a
/// packet refuses it by the contract its protocol rests on.
sde::Json as_contract_3(sde::Json document) {
  document.set("contract", 3);
  (void)document.erase("project_id");
  for (auto& group : document.find("groups")->as_object()) {
    (void)group.second.erase("write_epoch");
  }
  return document;
}

TEST_F(CutoverPacket, ItsMapsCarryGenerations) {
  sde::Json packet = base.packet;
  for (const char* name : {"before", "success", "abort"}) {
    packet.set(name, as_contract_3(*packet.find(name)));
  }
  EXPECT_EQ(refusal([&] { (void)load(resigned(packet)); }),
            "cutover protocol 1 requires placement map contract 4 or later");
}

TEST_F(StagingPacket, ItsMapsCarryGenerations) {
  sde::Json packet = base.packet;
  for (const char* name : {"current", "prepared"}) {
    packet.set(name, as_contract_3(*packet.find(name)));
  }
  EXPECT_EQ(refusal([&] { (void)load(resigned(packet)); }),
            "staging protocol 1 requires map contract 4 or later");
}

/// The map a plan starts from, loaded without its signature: the same fingerprint, which excludes
/// the signature, and not the signed document a plan names.
sde::PlacementMap unsigned_copy(const sde::Json& document, const sde::Model& model) {
  sde::Json bare = document;
  (void)bare.erase("signature");
  sde::LoadOptions options;
  options.model = &model;
  return sde::load_map(bare, options);
}

TEST_F(StagingPacket, StartsOnlyFromTheSignedMapItNames) {
  const sde::StagingPlan plan = load(resigned(base.packet));
  const sde::PlacementMap bare = unsigned_copy(at(plan.as_record(), {"current"}), base.model);
  ASSERT_EQ(bare.fingerprint(), plan.current().fingerprint());
  EXPECT_EQ(refusal([&] { plan.check_current(bare); }),
            "staging authorization does not name the signed current map");
}

TEST_F(IndexPacket, StartsOnlyFromTheSignedMapItNames) {
  const Case base = vector_case("143-index-build-adds-a-btree-in-place");
  const sde::IndexPlan plan = load(base);
  const sde::PlacementMap bare = unsigned_copy(at(plan.as_record(), {"current"}), base.model);
  ASSERT_EQ(bare.fingerprint(), plan.current().fingerprint());
  EXPECT_EQ(refusal([&] { plan.check_current(bare); }),
            "index build authorization does not name the signed current map");
}

TEST_F(StagingPacket, ItsOwnRulesRefuseBeforeAnyKeyIsTried) {
  // Rules no staging vector pins by their words: the staging vectors name the class only.
  const auto refused = [&](const std::function<void(sde::Json&)>& edit) {
    sde::Json packet = base.packet;
    edit(packet);
    return refusal([&] { (void)load(resigned(packet)); });
  };
  EXPECT_EQ(refused([](sde::Json& p) { p.set("kind", "sde-cutover"); }),
            "unsupported staging authorization kind or protocol");
  EXPECT_EQ(refused([](sde::Json& p) {
              at(p, {"current", "groups", "Event", "source", "layout"}).set("columns",
                                                                            sde::Json::object());
            }),
            "staging maps need explicit physical layouts");
}

TEST_F(IndexPacket, ANewIndexCannotTakeTheNameOfAnIndexInForce) {
  // `index/175` reuses a table's name; an index's is checked as well. The Order group keeps its
  // own table name here and declares an index under the name the build would add, the same in both
  // maps, so nothing but the reuse is refused.
  Case base = vector_case("175-index-build-cannot-reuse-a-name-in-force");
  const std::string taken = sde::index_build_name(base.packet.find("index_id")->as_string(), 1);
  for (const char* name : {"current", "prepared"}) {
    sde::Json& layout = at(base.packet, {name, "groups", "Order", "source", "layout"});
    layout.find("tables")->set("Order", "orders");
    sde::Json index = sde::Json::object();
    index.set("entity", "Order");
    index.set("name", taken);
    sde::Json columns = sde::Json::array();
    columns.as_array().push_back("placed_at");
    index.set("columns", std::move(columns));
    sde::Json indexes = sde::Json::array();
    indexes.as_array().push_back(std::move(index));
    layout.set("indexes", std::move(indexes));
  }
  EXPECT_EQ(refusal([&] { (void)load(base); }),
            "an index build cannot reuse a name the current map uses");
}

TEST_F(StagingPacket, EachRuleOfTheGroupsShapeHasItsOwnRefusal) {
  // The staging vectors name the class only, and these three rules refuse overlapping inputs, so
  // each is reached here on its own, with its own words.
  const auto refused = [&](const std::function<void(sde::Json&)>& edit) {
    sde::Json packet = base.packet;
    edit(packet);
    return refusal([&] { (void)load(resigned(packet)); });
  };
  // A current group mid-migration: it already has a maintained copy.
  EXPECT_EQ(refused([](sde::Json& p) {
              sde::Json& group = at(p, {"current", "groups", "Event"});
              const sde::Json& prepared = at(p, {"prepared", "groups", "Event"});
              group.set("derived", *prepared.find("derived"));
              group.set("also_write", *prepared.find("also_write"));
            }),
            "staging begins with a source-only group");
  // A prepared copy nobody writes to: no fan-out keeps it current.
  EXPECT_EQ(refused([](sde::Json& p) {
              (void)at(p, {"prepared", "groups", "Event"}).erase("also_write");
            }),
            "staging prepares exactly one maintained copy");
  // An empty list of copies loads as none, and is still not the shape of a source-only group.
  EXPECT_EQ(refused([](sde::Json& p) {
              at(p, {"current", "groups", "Event"}).set("derived", sde::Json::array());
            }),
            "staging group shape is not source-only to one maintained copy");
}

TEST_F(StagingPacket, ALayoutCoversExactlyTheGroupsEntities) {
  // Keep the source identical in both maps. A declared owner from another group reaches the
  // staging coverage check. An undeclared owner is refused earlier by the map loader.
  const auto with_extra_owner = [&](const std::string& owner) {
    sde::Json packet = base.packet;
    for (const char* name : {"current", "prepared"}) {
      sde::Json extra = sde::Json::object();
      extra.set("x", "text");
      at(packet, {name, "groups", "Event", "source", "layout", "columns"}).set(owner, extra);
    }
    return refusal([&] { (void)load(resigned(packet)); });
  };
  EXPECT_EQ(with_extra_owner("Order"), "staging layouts must cover exactly the group's entities");
  EXPECT_EQ(with_extra_owner("Ghost"),
            "staging authorization refused: group 'Event': 'Event@pg': layout names unknown entity "
            "'Ghost'");
}

TEST_F(StagingPacket, AFreshNameIsNotOneTheCurrentMapUses) {
  // Another group's table already holds the name the copy's first entity would take: the same in
  // both maps, so that group is unaffected and only the collision is refused.
  sde::Json packet = base.packet;
  const std::string taken = sde::staging_table_name(packet.find("stage_id")->as_string(), 1);
  for (const char* name : {"current", "prepared"}) {
    at(packet, {name, "groups", "Order", "source", "layout", "tables"}).set("Order", taken);
  }
  EXPECT_EQ(refusal([&] { (void)load(resigned(packet)); }),
            "staging cannot reuse a current physical name");
}

TEST_F(CutoverPacket, ATerminalSourceIsNamed) {
  // A map loads a materialisation with an empty id; the map a cutover publishes may not have one.
  sde::Json packet = base.packet;
  at(packet, {"success", "groups", "Event", "source"}).set("id", "");
  EXPECT_EQ(refusal([&] { (void)load(resigned(packet)); }),
            "cutover terminal source must have a nonempty string id");
}

// ── Generation advance ──────────────────────────────────────────────────────────────────────────

class AdvancePacket : public ::testing::Test {
 protected:
  Signer signer{"the packets' unit tests"};
  Case base = vector_case("201-advance-raises-one-group-by-one-generation");

  [[nodiscard]] sde::Json resigned(sde::Json packet) const {
    return signer.resigned(std::move(packet), {"before", "after"});
  }
  [[nodiscard]] sde::AdvancePlan load(const sde::Json& packet) const {
    return sde::load_advance_plan(packet, base.model, std::string(kProject), signer.keys());
  }
  /// What the loader says to the vector's packet after an edit, its maps and itself signed again.
  [[nodiscard]] std::string refused(const std::function<void(sde::Json&)>& edit) const {
    sde::Json packet = base.packet;
    edit(packet);
    return refusal([&] { (void)load(resigned(packet)); });
  }
  /// The same for an edit that leaves a map something nobody can sign: only the envelope is.
  [[nodiscard]] std::string refused_envelope(const std::function<void(sde::Json&)>& edit) const {
    sde::Json packet = resigned(base.packet);
    edit(packet);
    return refusal([&] { (void)load(signer.signed_document(packet)); });
  }
  static void in_both_maps(sde::Json& packet, const std::function<void(sde::Json&)>& edit) {
    for (const char* name : {"before", "after"}) edit(*packet.find(name));
  }
};

TEST_F(AdvancePacket, LoadsWhatTheControlPlaneSigned) {
  const sde::AdvancePlan plan = load(resigned(base.packet));
  EXPECT_EQ(plan.verified_with(), "k");
  EXPECT_EQ(plan.advance_id(), std::string(32, '7'));
  EXPECT_EQ(plan.project_id(), kProject);
  EXPECT_EQ(plan.group(), "Event");
  EXPECT_EQ(plan.pause_budget_ms(), 30000);
  EXPECT_EQ(plan.source_epoch(), 1);
  EXPECT_EQ(plan.next_epoch(), 2);
  EXPECT_EQ(plan.before().placement_of("Event").write_epoch, plan.source_epoch());
  EXPECT_EQ(plan.after().placement_of("Event").write_epoch, plan.next_epoch());
  // Nothing else in the group moved, and the other group moved not at all.
  EXPECT_EQ(plan.before().placement_of("Event").source.layout.tables,
            plan.after().placement_of("Event").source.layout.tables);
  EXPECT_EQ(plan.before().placement_of("Order").write_epoch,
            plan.after().placement_of("Order").write_epoch);
  EXPECT_EQ(plan.after_payload(), sde::canonical_bytes(at(plan.as_record(), {"after"})));
}

TEST_F(AdvancePacket, LoadsWhatAControlPlaneSignedWithES256) {
  // A control plane whose key has no Ed25519 - a hardware module's - signs the envelope and both
  // maps with ES256, and the packet loads as it does signed with Ed25519.
  const Signer p256{"", true};
  const sde::AdvancePlan plan = sde::load_advance_plan(
      p256.resigned(base.packet, {"before", "after"}), base.model, std::string(kProject),
      p256.keys());
  EXPECT_EQ(plan.verified_with(), "k");
  EXPECT_EQ(plan.group(), "Event");
  EXPECT_EQ(plan.next_epoch(), 2);
  EXPECT_EQ(plan.before().fingerprint(), load(resigned(base.packet)).before().fingerprint());
}

TEST_F(AdvancePacket, ItsFingerprintCoversItsMapsAsTheyWereSigned) {
  // The vector's packet under the vector's key and the same packet signed again here: the maps'
  // fingerprints leave their signatures out, and the packet's holds the maps whole.
  sde::PublicKeys vector_keys = [] {
    const auto directory =
        vectors_root() / "migration" / "201-advance-raises-one-group-by-one-generation";
    std::map<std::string, std::string> keys;
    const sde::Json encoded = read_json(directory / "keys.json");
    for (const auto& [name, value] : encoded.as_object()) {
      keys.emplace(name, *sde::detail::base64_decode(value.as_string()));
    }
    return sde::PublicKeys::named(std::move(keys));
  }();
  const sde::AdvancePlan signed_by_the_vector =
      sde::load_advance_plan(base.packet, base.model, std::string(kProject), vector_keys);
  const sde::AdvancePlan signed_here = load(resigned(base.packet));
  EXPECT_EQ(signed_here.before().fingerprint(), signed_by_the_vector.before().fingerprint());
  EXPECT_EQ(signed_here.after().fingerprint(), signed_by_the_vector.after().fingerprint());
  EXPECT_NE(signed_here.fingerprint(), signed_by_the_vector.fingerprint());
}

TEST_F(AdvancePacket, StartsOnlyFromTheSignedMapItNames) {
  const sde::AdvancePlan plan = load(resigned(base.packet));
  plan.check_current(plan.before());
  EXPECT_EQ(refusal([&] { plan.check_current(plan.after()); }),
            "advance authorization does not name the signed current map");
  const sde::PlacementMap bare = unsigned_copy(at(plan.as_record(), {"before"}), base.model);
  ASSERT_EQ(bare.fingerprint(), plan.before().fingerprint());
  EXPECT_EQ(refusal([&] { plan.check_current(bare); }),
            "advance authorization does not name the signed current map");
}

TEST_F(AdvancePacket, AnIntegralNumberIsAnIntegerHoweverItIsWritten) {
  const sde::Json packet = resigned(base.packet);
  sde::Json spelled = packet;
  spelled.set("pause_budget_ms", sde::Json::from_lexeme("30000.0"));
  spelled.set("protocol", sde::Json::from_lexeme("1.0"));
  const sde::AdvancePlan plan = load(spelled);
  EXPECT_EQ(plan.fingerprint(), load(packet).fingerprint());
  EXPECT_TRUE(plan.as_record().find("pause_budget_ms")->as_number().integer);
  EXPECT_EQ(plan.as_record(), load(packet).as_record());
}

TEST_F(AdvancePacket, ItsRefusalsNameAnAdvance) {
  // The reference's helpers shared with the cutover packet say "cutover" unless told otherwise.
  sde::Json packet = resigned(base.packet);
  packet.set("advance_id", "ADVANCE");
  EXPECT_EQ(refusal([&] { (void)load(packet); }),
            "advance advance_id must be 32 lowercase hexadecimal digits");
  packet = resigned(base.packet);
  packet.set("project_id", 7);
  EXPECT_EQ(refusal([&] { (void)load(packet); }),
            "advance project_id must be 32 lowercase hexadecimal digits");
  packet = resigned(base.packet);
  (void)at(packet, {"before"}).erase("signature");
  EXPECT_EQ(refusal([&] { (void)load(signer.signed_document(packet)); }),
            "advance signature must be an object");
  EXPECT_EQ(refusal([&] { (void)load(sde::Json::array()); }),
            "advance authorization must be an object");
  packet = resigned(base.packet);
  packet.find("signature")->set("note", "added after signing");
  EXPECT_EQ(refusal([&] { (void)load(packet); }),
            "advance signatures have missing or unknown fields");
  packet = resigned(base.packet);
  packet.find("signature")->set("alg", "rsa");
  EXPECT_EQ(refusal([&] { (void)load(packet); }),
            "advance signatures must use ed25519 or es256 and canonical base64");
  packet = resigned(base.packet);
  packet.find("signature")->set("key_id", 5);
  EXPECT_EQ(refusal([&] { (void)load(packet); }), "advance signature key_id must be a string");
}

TEST_F(AdvancePacket, ItsOwnRulesRefuseBeforeAnyKeyIsTried) {
  // Rules no vector pins by a second spelling. Nothing is signed again: each of these is refused
  // before a signature is looked at, so the packet's stale one is not what refuses.
  const auto unsigned_refusal = [&](const std::function<void(sde::Json&)>& edit) {
    sde::Json packet = resigned(base.packet);
    edit(packet);
    return refusal([&] { (void)load(packet); });
  };
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("group", ""); }),
            "advance group must be a nonempty string");
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("group", 7); }),
            "advance group must be a nonempty string");
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { (void)p.erase("pause_budget_ms"); }),
            "advance authorization has missing or unknown fields");
  const std::string budget = "advance pause_budget_ms must be a positive safe integer";
  for (const char* lexeme : {"0", "-1", "1.5", "9007199254740992", "99999999999999999999"}) {
    EXPECT_EQ(unsigned_refusal([&](sde::Json& p) {
                p.set("pause_budget_ms", sde::Json::from_lexeme(lexeme));
              }),
              budget)
        << lexeme;
  }
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("pause_budget_ms", true); }), budget);
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("pause_budget_ms", "30000"); }), budget);
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("pause_budget_ms", nullptr); }), budget);
  const std::string protocol = "unsupported advance authorization kind or protocol";
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("protocol", 0); }), protocol);
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("protocol", true); }), protocol);
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("protocol", "1"); }), protocol);
  EXPECT_EQ(unsigned_refusal([](sde::Json& p) { p.set("kind", 1); }), protocol);
}

TEST_F(AdvancePacket, TheLongestPauseBudgetANumberHoldsIsTaken) {
  sde::Json packet = base.packet;
  packet.set("pause_budget_ms", sde::Json::from_lexeme("9007199254740991"));
  EXPECT_EQ(load(resigned(packet)).pause_budget_ms(), 9007199254740991);
}

TEST_F(AdvancePacket, ItsMapsCarryGenerations) {
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) { map = as_contract_3(map); });
            }),
            "an advance requires map contract 4 or later: it changes a write generation, and an "
            "earlier map has none");
}

TEST_F(AdvancePacket, ItsMapsAreObjectsAllTheWayDown) {
  EXPECT_EQ(refused_envelope([](sde::Json& p) { p.set("before", sde::Json::array()); }),
            "advance before must be an object");
  EXPECT_EQ(refused_envelope([](sde::Json& p) { p.set("after", "map"); }),
            "advance after must be an object");
  EXPECT_EQ(refused([](sde::Json& p) { at(p, {"after"}).set("groups", sde::Json::array()); }),
            "advance groups must be an object");
  EXPECT_EQ(refused([](sde::Json& p) {
              at(p, {"after", "groups"}).set("Event", sde::Json::array());
            }),
            "advance group must be an object");
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) {
                at(map, {"groups", "Event"}).set("derived", "Event@ch");
              });
            }),
            "advance derived copies must be an array");
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) {
                at(map, {"groups", "Event"}).set("source", sde::Json::array());
              });
            }),
            "advance materialization must be an object");
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) {
                at(map, {"groups", "Event", "derived"}).as_array().emplace_back("Event@ch");
              });
            }),
            "advance materialization must be an object");
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) {
                at(map, {"groups", "Event", "source"}).set("layout", sde::Json::array());
              });
            }),
            "advance layout must be an object");
}

TEST_F(AdvancePacket, ALayoutIsWrittenOut) {
  // With no column in it, it is not one anybody can fence a table by.
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) {
                at(map, {"groups", "Event", "source", "layout"}).set("columns",
                                                                     sde::Json::object());
              });
            }),
            "advance maps need explicit physical layouts");
  // Of a copy as of the source, and of any value the reference reads as present.
  EXPECT_EQ(refused([](sde::Json& p) {
              in_both_maps(p, [](sde::Json& map) {
                sde::Json layout = sde::Json::object();
                layout.set("auto", 1);
                at(map, {"groups", "Event", "derived"}).as_array().front().set("layout", layout);
              });
            }),
            "advance maps need explicit physical layouts");
}

TEST_F(AdvancePacket, AMapOrEncodingRefusalInsideItIsTheAdvances) {
  EXPECT_EQ(refused([](sde::Json& p) {
              at(p, {"after", "groups", "Event"}).set("write_epoch", true);
            }).rfind("advance authorization refused: group 'Event'", 0),
            0U);
  // A group the model has and the next map does not place: the map loader's rule, so neither map
  // of a packet can hold another set of groups than the model's.
  EXPECT_EQ(refused([](sde::Json& p) { (void)at(p, {"after", "groups"}).erase("Order"); })
                .rfind("advance authorization refused: the map does not place these groups", 0),
            0U);
  sde::Json packet = resigned(base.packet);
  at(packet, {"after", "groups", "Event"}).set("write_epoch", sde::Json::from_lexeme("2.5"));
  EXPECT_EQ(refusal([&] { (void)load(packet); }).rfind("advance authorization refused: ", 0), 0U);
}

TEST_F(AdvancePacket, TheEnvelopeIsVerifiedBeforeTheMapsAreRead) {
  // An envelope nobody signed says nothing about its maps: the refusal is the signature's.
  sde::Json packet = resigned(base.packet);
  packet.set("before", "not a map");
  const std::string said = refusal([&] { (void)load(packet); });
  EXPECT_EQ(said.rfind("advance authorization refused: ", 0), 0U) << said;
  EXPECT_EQ(said.find("must be an object"), std::string::npos) << said;
}

TEST_F(AdvancePacket, AKeyTheCallerDidNotConfigureVerifiesNothing) {
  const Signer stranger{"somebody else"};
  const sde::Json packet = stranger.resigned(base.packet, {"before", "after"});
  EXPECT_EQ(refusal([&] { (void)load(packet); }).rfind("advance authorization refused: ", 0), 0U);
}

}  // namespace
