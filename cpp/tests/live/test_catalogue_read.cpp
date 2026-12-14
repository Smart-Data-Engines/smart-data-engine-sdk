/// An opening session reads the catalogue once a binding (format contract section 7c), on live
/// engines: the cases of the reference's `test_catalogue_read_live.py`.
///
/// The fence state and the schema of every table of the groups with a write generation are read in
/// a number of statements that does not depend on how many tables there are, with the same answers
/// and the same first refusal as the check table by table; and a fence made after the opening reads
/// the engine. The statements are counted on their way to the server: by a proxy that reads the
/// PostgreSQL protocol, and by one that sees each ClickHouse request.

#include <cstddef>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include <gtest/gtest.h>

#include "live/live.hpp"
#include "live/sides.hpp"
#include "sde/errors.hpp"
#include "sde/layout.hpp"
#include "sde/model.hpp"
#include "sde/placement.hpp"
#include "sde/provisioning.hpp"
#include "sde/session.hpp"
#include "sde/write_fence.hpp"

#ifdef SDE_LIVE_POSTGRES
#include <libpq-fe.h>

#include "engines/postgres/connection.hpp"
#include "live/statement_counter.hpp"
#endif
#ifdef SDE_LIVE_CLICKHOUSE
#include "engines/clickhouse/dsn.hpp"
#include "live/http_stub.hpp"
#endif

namespace {

using sde::live::Side;
using sde::live::side_of;

const std::string kProject(32, '7');

std::string group_name(int n) {
  std::string digits = std::to_string(n);
  return "G" + std::string(3 - digits.size(), '0') + digits;
}

std::string lower(std::string text) {
  for (char& c : text) c = c == 'G' ? 'g' : c;
  return text;
}

/// One entity a group, each with a timestamp: PostgreSQL reports `timestamptz` as `timestamp with
/// time zone`, and the check asks the server whether the two spellings are one type.
sde::Model groups_model(int groups) {
  std::string entities;
  for (int n = 0; n < groups; ++n) {
    entities += std::string(n == 0 ? "" : ", ") + R"({"name": ")" + group_name(n) +
                R"(", "fields": [{"name": "id", "type": "int64"}, {"name": "value", "type": "int32"},)"
                R"( {"name": "at", "type": "timestamptz"}], "key": ["id"]})";
  }
  return sde::load_neutral_model(R"({"entities": [)" + entities + "]}");
}

/// Each group a source and a copy on one binding, `e`, with a write generation (contract 4);
/// `indexed`, a map of contract 5 whose every table declares an index on `value`.
sde::PlacementMap placed(const sde::Model& model, const std::string& dialect, int groups,
                         const std::string& tag, bool indexed = false) {
  const std::string columns = R"({"id": ")" + sde::column_type("int64", dialect) +
                              R"(", "value": ")" + sde::column_type("int32", dialect) +
                              R"(", "at": ")" + sde::column_type("timestamptz", dialect) + R"("})";
  const auto material = [&](const std::string& id, const std::string& entity,
                            const std::string& table) {
    std::string indexes;
    if (indexed) {
      indexes = R"(, "indexes": [{"entity": ")" + entity + R"(", "name": ")" + table +
                R"(_value", "columns": ["value"])" +
                (dialect == "clickhouse" ? R"(, "method": "minmax", "granularity": 1)" : "") + "}]";
    }
    return R"({"engine": "e", "id": ")" + id + R"(", "layout": {"tables": {")" + entity + R"(": ")" +
           table + R"("}, "columns": {")" + entity + R"(": )" + columns + "}" + indexes + "}}";
  };
  std::string body = R"({"contract": )" + std::string(indexed ? "5" : "4") +
                     R"(, "project_id": ")" + kProject + R"(", "model_version": ")" +
                     model.version() + R"(", "map_version": 1, "groups": {)";
  for (int n = 0; n < groups; ++n) {
    const std::string name = group_name(n);
    std::string copy = material(name + "@copy", name, tag + "_c_" + lower(name));
    copy.pop_back();
    body += std::string(n == 0 ? "" : ", ") + "\"" + name + R"(": {"write_epoch": 1, "source": )" +
            material(name + "@source", name, tag + "_t_" + lower(name)) + R"(, "derived": [)" +
            copy + R"(, "lag_budget_ms": 60000}], "also_write": [")" + name + R"(@copy"]})";
  }
  body += "}}";
  sde::LoadOptions options;
  options.model = &model;
  return sde::load_map(body, options);
}

sde::SessionOptions with_project() {
  sde::SessionOptions options;
  options.project_id = kProject;
  return options;
}

/// An adapter of the side's provisioning login whose statements are counted on their way.
class Counted {
 public:
  virtual ~Counted() = default;
  [[nodiscard]] virtual sde::Engine& engine() = 0;
  [[nodiscard]] virtual std::size_t statements() const = 0;
};

#ifdef SDE_LIVE_POSTGRES
/// A keyword of a DSN as libpq reads it, or `otherwise`.
std::string keyword_of(const std::string& dsn, std::string_view keyword, std::string otherwise) {
  char* error = nullptr;
  PQconninfoOption* options = PQconninfoParse(dsn.c_str(), &error);
  if (options == nullptr) {
    PQfreemem(error);
    return otherwise;
  }
  for (const PQconninfoOption* option = options; option->keyword != nullptr; ++option) {
    if (option->val != nullptr && keyword == option->keyword && *option->val != '\0') {
      otherwise = option->val;
    }
  }
  PQconninfoFree(options);
  return otherwise;
}

class CountedPostgres final : public Counted {
 public:
  explicit CountedPostgres(const std::string& dsn)
      : counter_(keyword_of(dsn, "host", "127.0.0.1"), keyword_of(dsn, "port", "5432")),
        engine_(sde::live::conninfo(dsn, {{"host", "127.0.0.1"},
                                          {"port", std::to_string(counter_.port())},
                                          {"sslmode", "disable"}})) {
    engine_.connect();
  }
  [[nodiscard]] sde::Engine& engine() override { return engine_; }
  [[nodiscard]] std::size_t statements() const override { return counter_.statements(); }

 private:
  sde::live::StatementCounter counter_;  // first: it outlives the adapter's connection
  sde::PostgresEngine engine_;
};
#endif

#ifdef SDE_LIVE_CLICKHOUSE
class CountedClickHouse final : public Counted {
 public:
  explicit CountedClickHouse(const std::string& dsn)
      : target_(sde::detail::clickhouse::parse_dsn(dsn)),
        proxy_(target_.host, target_.port,
               [](const std::string&) { return sde::live::ForwardingProxy::Action::relay; }),
        engine_(sde::live::with_port(dsn, proxy_.port())) {
    engine_.connect();
  }
  [[nodiscard]] sde::Engine& engine() override { return engine_; }
  [[nodiscard]] std::size_t statements() const override { return proxy_.seen().size(); }

 private:
  sde::detail::clickhouse::Target target_;
  sde::live::ForwardingProxy proxy_;  // before the adapter: it outlives the adapter's requests
  sde::ClickHouseEngine engine_;
};
#endif

std::unique_ptr<Counted> counted(const Side& side) {
#ifdef SDE_LIVE_POSTGRES
  if (side.dialect() == "postgres") return std::make_unique<CountedPostgres>(side.operator_dsn());
#endif
#ifdef SDE_LIVE_CLICKHOUSE
  if (side.dialect() == "clickhouse") return std::make_unique<CountedClickHouse>(side.operator_dsn());
#endif
  return nullptr;
}

/// The same adapter without a catalogue read: the check goes table by table.
class ByTable final : public sde::Engine {
 public:
  explicit ByTable(sde::Engine& inner) : inner_(inner) {}
  [[nodiscard]] std::string_view dialect() const noexcept override { return inner_.dialect(); }
  std::vector<sde::PhysicalFinding> ensure_schema(const sde::PhysicalLayout& layout,
                                                  const sde::Keys& keys) override {
    return inner_.ensure_schema(layout, keys);
  }
  void insert(const std::string& table, const sde::Row& values) override {
    inner_.insert(table, values);
  }
  std::optional<sde::Row> get(const std::string& table, const sde::Row& key) override {
    return inner_.get(table, key);
  }
  void transaction(const std::function<void()>& body) override { inner_.transaction(body); }
  [[nodiscard]] sde::Capabilities capabilities() noexcept override {
    sde::Capabilities offered = inner_.capabilities();
    offered.catalogue = nullptr;
    return offered;
  }

 private:
  sde::Engine& inner_;
};

/// A wrapper of an adapter that answers the schema check itself, as a client's wrapper may: its
/// capabilities are the adapter's, with `schema` its own, which refuses.
class AnswersItsSchema final : public sde::Engine, public sde::SchemaValidator {
 public:
  explicit AnswersItsSchema(sde::Engine& inner) : inner_(inner) {}
  [[nodiscard]] std::string_view dialect() const noexcept override { return inner_.dialect(); }
  std::vector<sde::PhysicalFinding> ensure_schema(const sde::PhysicalLayout& layout,
                                                  const sde::Keys& keys) override {
    return inner_.ensure_schema(layout, keys);
  }
  void insert(const std::string& table, const sde::Row& values) override {
    inner_.insert(table, values);
  }
  std::optional<sde::Row> get(const std::string& table, const sde::Row& key) override {
    return inner_.get(table, key);
  }
  void transaction(const std::function<void()>& body) override { inner_.transaction(body); }
  [[nodiscard]] sde::Capabilities capabilities() noexcept override {
    sde::Capabilities offered = inner_.capabilities();
    offered.schema = this;
    return offered;
  }
  std::vector<sde::PhysicalFinding> validate_schema(const sde::PhysicalLayout& /*layout*/,
                                                    const sde::Keys& /*keys*/) override {
    throw sde::EngineError("the client's own check");
  }

 private:
  sde::Engine& inner_;
};

/// A fence backend of the client's own that refuses to say anything: what a check reaches through
/// a wrapper's own fences.
class RefusingFences final : public sde::FenceBackend {
 public:
  sde::FenceMetadata metadata(const std::string& /*table*/) override {
    throw sde::EngineError("the client's own fence");
  }
  void add_column(const std::string& /*table*/) override { unreachable(); }
  void add_constraint(const std::string& /*table*/, const std::string& /*name*/,
                      const std::string& /*expression*/) override {
    unreachable();
  }
  void drop_constraint(const std::string& /*table*/, const std::string& /*name*/) override {
    unreachable();
  }
  void change_constraints(const std::string& /*table*/,
                          const std::vector<std::pair<std::string, std::string>>& /*add*/,
                          const std::vector<std::string>& /*drop*/) override {
    unreachable();
  }
  void drain(const std::string& /*table*/, const std::string& /*project_id*/,
             const std::string& /*hold*/) override {
    unreachable();
  }
  void restore(const std::string& /*table*/, const std::string& /*project_id*/,
               const std::string& /*hold*/) override {
    unreachable();
  }

 private:
  [[noreturn]] static void unreachable() { throw sde::EngineError("a session opening changes no fence"); }
};

/// A wrapper of an adapter whose fences are its own, as a fence on a connection kept for DDL is: its
/// capabilities are the adapter's, with `fences` its own.
class AnswersItsFences final : public sde::Engine, public sde::Fencable {
 public:
  explicit AnswersItsFences(sde::Engine& inner) : inner_(inner) {}
  [[nodiscard]] std::string_view dialect() const noexcept override { return inner_.dialect(); }
  std::vector<sde::PhysicalFinding> ensure_schema(const sde::PhysicalLayout& layout,
                                                  const sde::Keys& keys) override {
    return inner_.ensure_schema(layout, keys);
  }
  void insert(const std::string& table, const sde::Row& values) override {
    inner_.insert(table, values);
  }
  std::optional<sde::Row> get(const std::string& table, const sde::Row& key) override {
    return inner_.get(table, key);
  }
  void transaction(const std::function<void()>& body) override { inner_.transaction(body); }
  [[nodiscard]] sde::Capabilities capabilities() noexcept override {
    sde::Capabilities offered = inner_.capabilities();
    offered.fences = this;
    return offered;
  }
  sde::WriteFence write_fence(const std::string& table, const std::string& project_id) override {
    return sde::WriteFence(backend_, table, project_id);
  }

 private:
  sde::Engine& inner_;
  RefusingFences backend_;
};

std::string refusal_of(const std::function<void()>& body) {
  try {
    body();
  } catch (const sde::MigrationRefused& refused) {
    return refused.what();
  }
  return "(no refusal)";
}

class CatalogueRead : public ::testing::TestWithParam<std::string> {};

TEST_P(CatalogueRead, AnOpeningSendsAsManyStatementsForOneGroupAsForTwenty) {
  // With an index declared on every table too: ClickHouse reads its data-skipping indexes once a
  // read of the catalogue, not once a layout.
  const std::unique_ptr<Side> side = side_of(GetParam());
  SDE_REQUIRE_SIDE(side, GetParam());
  const std::unique_ptr<Counted> through = counted(*side);
  for (const bool indexed : {false, true}) {
    std::map<int, std::size_t> counts;
    for (const int groups : {1, 4, 20}) {
      const sde::Model model = groups_model(groups);
      const sde::PlacementMap map = placed(model, side->dialect(), groups,
                                           (indexed ? "i" : "n") + std::to_string(groups), indexed);
      sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
      const std::size_t before = through->statements();
      { const sde::Session session(model, map, {{"e", &through->engine()}}, with_project()); }
      counts[groups] = through->statements() - before;
    }
    EXPECT_GT(counts[1], 0U) << "indexed " << indexed;
    EXPECT_EQ(counts[4], counts[1]) << "indexed " << indexed;
    EXPECT_EQ(counts[20], counts[1]) << "indexed " << indexed;
  }
}

TEST_P(CatalogueRead, TheFirstRefusalAndItsWordsAreTheCheckByTables) {
  // Two tables a session refuses - one whose write epoch column has another definition, one with
  // no fence - in two groups: the first in name order is refused, in the words of the check table
  // by table.
  const std::unique_ptr<Side> side = side_of(GetParam());
  SDE_REQUIRE_SIDE(side, GetParam());
  const sde::Model model = groups_model(3);
  const sde::PlacementMap map = placed(model, side->dialect(), 3, "f");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  if (side->dialect() == "postgres") {
    side->run("ALTER TABLE \"f_c_g001\" ALTER COLUMN __sde_write_epoch DROP DEFAULT");
    side->run("DROP TABLE \"f_t_g002\"");
    side->run("CREATE TABLE \"f_t_g002\" (id bigint, value integer, at timestamptz)");
  } else {
    side->run("ALTER TABLE `f_c_g001` MODIFY COLUMN __sde_write_epoch Int64 DEFAULT 1");
    side->run("DROP TABLE `f_t_g002` SYNC");
    side->run("CREATE TABLE `f_t_g002` (id Int64, value Int32, at DateTime64(6, 'UTC')) "
              "ENGINE = MergeTree ORDER BY id");
  }
  ByTable by_table(side->engine());
  const std::string by_catalogue = refusal_of(
      [&] { const sde::Session session(model, map, {{"e", &side->engine()}}, with_project()); });
  EXPECT_EQ(by_catalogue, refusal_of([&] {
              const sde::Session session(model, map, {{"e", &by_table}}, with_project());
            }));
  EXPECT_NE(by_catalogue.find("incompatible definition"), std::string::npos) << by_catalogue;
}

TEST_P(CatalogueRead, AFenceMadeAfterTheOpeningReadsTheEngine) {
  const std::unique_ptr<Side> side = side_of(GetParam());
  SDE_REQUIRE_SIDE(side, GetParam());
  EXPECT_NE(side->engine().capabilities().catalogue, nullptr);
  const std::unique_ptr<Counted> through = counted(*side);
  const sde::Model model = groups_model(2);
  const sde::PlacementMap map = placed(model, side->dialect(), 2, "s");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  { const sde::Session session(model, map, {{"e", &through->engine()}}, with_project()); }
  const std::size_t before = through->statements();
  sde::WriteFence fence =
      through->engine().capabilities().fences->write_fence("s_t_g000", kProject);
  EXPECT_TRUE(fence.state().complete());
  EXPECT_GT(through->statements(), before);
}

TEST_P(CatalogueRead, AWrapperThatAnswersTheSchemaCheckIsCheckedThroughIt) {
  // Only one object answering the read, the schema check and the fences reads its catalogue: a
  // wrapper that answers the schema check itself is checked through it, table by table, as
  // before. The adapter itself opens, the control.
  const std::unique_ptr<Side> side = side_of(GetParam());
  SDE_REQUIRE_SIDE(side, GetParam());
  const sde::Model model = groups_model(2);
  const sde::PlacementMap map = placed(model, side->dialect(), 2, "w");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  AnswersItsSchema wrapper(side->engine());
  std::string refused;
  try {
    const sde::Session session(model, map, {{"e", &wrapper}}, with_project());
  } catch (const sde::EngineError& error) {
    refused = error.what();
  }
  EXPECT_EQ(refused, "the client's own check");
  { const sde::Session session(model, map, {{"e", &side->engine()}}, with_project()); }
}

TEST_P(CatalogueRead, AWrapperWhoseFencesAreItsOwnIsCheckedThroughThem) {
  // A wrapper whose fences are its own - a connection kept for DDL, as the adapters advise - is
  // checked through them, table by table, as before: the read of the catalogue answers only for an
  // object that answers the schema check and the fences too.
  const std::unique_ptr<Side> side = side_of(GetParam());
  SDE_REQUIRE_SIDE(side, GetParam());
  const sde::Model model = groups_model(2);
  const sde::PlacementMap map = placed(model, side->dialect(), 2, "pf");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  AnswersItsFences wrapper(side->engine());
  std::string refused;
  try {
    const sde::Session session(model, map, {{"e", &wrapper}}, with_project());
  } catch (const sde::EngineError& error) {
    refused = error.what();
  }
  EXPECT_EQ(refused, "the client's own fence");
}

INSTANTIATE_TEST_SUITE_P(Engines, CatalogueRead, ::testing::ValuesIn(sde::live::dialects()),
                         sde::live::dialect_name);

#ifdef SDE_LIVE_POSTGRES
TEST(CatalogueReadPostgres, ADriverFailureWithoutAServerStateIsNotAStatementRefusal) {
  using sde::detail::postgres::ServerError;
  EXPECT_FALSE(ServerError("client error", "").statement_refused());
  EXPECT_FALSE(ServerError("incomplete state", "42").statement_refused());
  EXPECT_FALSE(ServerError("connection failure", "08006").statement_refused());
  EXPECT_FALSE(ServerError("cancelled", "57014").statement_refused());
  EXPECT_FALSE(ServerError("shut down", "57P01").statement_refused());
  EXPECT_TRUE(ServerError("permission denied", "42501").statement_refused());
}

TEST(CatalogueReadPostgres, ANameTheServerCannotTakeLeavesTheFirstRefusalToTheGroupBeforeIt) {
  // PostgreSQL takes no NUL in text, and a map may name a table with one. The read of the catalogue
  // names every table of the binding at once; libpq ends the text at the NUL, and the server refuses
  // what is left (22P02). The check goes table by table, and group A, whose generation is not the
  // one provisioned, is refused first, as it was.
  const std::unique_ptr<Side> side = side_of("postgres");
  SDE_REQUIRE_SIDE(side, "postgres");
  const sde::Model model = sde::load_neutral_model(R"({"entities": [
      {"name": "A", "fields": [{"name": "id", "type": "int64"}, {"name": "value", "type": "int32"}],
       "key": ["id"]},
      {"name": "B", "fields": [{"name": "id", "type": "int64"}, {"name": "value", "type": "int32"}],
       "key": ["id"]}]})");
  const auto placed_ab = [&](const std::string& b_table, int a_epoch) {
    const auto group = [](const std::string& name, const std::string& table, int epoch) {
      return "\"" + name + R"(": {"write_epoch": )" + std::to_string(epoch) +
             R"(, "source": {"engine": "e", "id": ")" + name + R"(@source", "layout": {"tables": {")" +
             name + R"(": ")" + table + R"("}, "columns": {")" + name +
             R"(": {"id": "bigint", "value": "integer"}}}}})";
    };
    sde::LoadOptions options;
    options.model = &model;
    return sde::load_map(R"({"contract": 4, "project_id": ")" + kProject + R"(", "model_version": ")" +
                             model.version() + R"(", "map_version": 1, "groups": {)" +
                             group("A", "nul_a", a_epoch) + ", " + group("B", b_table, 1) + "}}",
                         options);
  };
  sde::prepare_schema(model, placed_ab("nul_b", 1), {{"e", &side->engine()}}, kProject);
  const sde::PlacementMap opening = placed_ab(R"(nul_b\u0000x)", 2);
  ByTable by_table(side->engine());
  const std::string by_catalogue = refusal_of(
      [&] { const sde::Session session(model, opening, {{"e", &side->engine()}}, with_project()); });
  EXPECT_EQ(by_catalogue, refusal_of([&] {
              const sde::Session session(model, opening, {{"e", &by_table}}, with_project());
            }));
  EXPECT_EQ(by_catalogue.rfind("the write generation for A is not active", 0), 0U) << by_catalogue;
}

TEST(CatalogueReadPostgres, NoReadIsMadeInsideAnApplicationTransaction) {
  // PostgreSQL aborts a transaction at a statement it refuses, and every statement of the check by
  // table after it would be refused too: inside the application's transaction the adapter reads no
  // catalogue, and the check goes table by table, as it did.
  const std::unique_ptr<Side> side = side_of("postgres");
  SDE_REQUIRE_SIDE(side, "postgres");
  const sde::Model model = groups_model(1);
  const sde::PlacementMap map = placed(model, "postgres", 1, "tx");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  sde::CatalogueReader* reader = side->engine().capabilities().catalogue;
  ASSERT_NE(reader, nullptr);
  const std::vector<std::string> tables{"tx_c_g000", "tx_t_g000"};
  EXPECT_NE(reader->catalogue(tables), nullptr);
  side->engine().transaction([&] { EXPECT_EQ(reader->catalogue(tables), nullptr); });
  EXPECT_NE(reader->catalogue(tables), nullptr);
}

TEST(CatalogueReadPostgres, AConnectionCutUnderTheReadRaisesWithTheServersWords) {
  // The connection dies under the opening: the call that meets it raises what the server said
  // (docs/failure-semantics.md), as the first statement of the check by table did. Nothing before
  // the check sends a statement, so the read of the catalogue is that call; it is not taken for a
  // refusal of the read, and the check does not go on table by table on a closed connection.
  const std::unique_ptr<Side> side = side_of("postgres");
  SDE_REQUIRE_SIDE(side, "postgres");
  const sde::Model model = groups_model(2);
  const sde::PlacementMap map = placed(model, "postgres", 2, "cut");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  const std::string name = "sde_cut_" + sde::live::fresh(8);
  sde::PostgresEngine cut(sde::live::conninfo(side->operator_dsn(), {{"application_name", name}}));
  cut.connect();
  side->run("SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE application_name = '" +
            name + "'");
  std::string refused;
  try {
    const sde::Session session(model, map, {{"e", &cut}}, with_project());
  } catch (const sde::EngineError& error) {
    refused = error.what();
  }
  EXPECT_NE(refused.find("terminating connection due to administrator"), std::string::npos)
      << refused;
}
#endif

#ifdef SDE_LIVE_CLICKHOUSE
TEST(CatalogueReadClickHouse, ALoginWhoseAnswersAreLimitedOpensAsItDid) {
  // A ClickHouse login whose profile caps the rows of an answer: every statement of the library
  // makes that an error rather than a shorter answer (format contract section 7o). The cap is
  // above what connecting reads, and below the read of the catalogue, which answers a row a column
  // of every table of the binding at once; so the check goes table by table, where no statement
  // answers more than a table's columns, and the session opens as it did.
  const std::unique_ptr<Side> side = side_of("clickhouse");
  SDE_REQUIRE_SIDE(side, "clickhouse");
  const sde::live::ClickHouseAdmin root(*sde::live::dsn_from("SDE_CLICKHOUSE_DSN"));
  const sde::Json counted_settings =
      *root.rows("SELECT toString(count()) AS n FROM system.settings")[0].find("n");
  const int cap = std::stoi(counted_settings.as_string()) + 100;
  const int width = cap / 40 + 5;  // 40 tables of `width` columns and the epoch's: over the cap
  std::string fields = R"({"name": "id", "type": "int64"})";
  std::string columns = R"({"id": "Int64")";
  for (int n = 0; n < width; ++n) {
    std::string field = std::to_string(n);
    field = "f" + std::string(3 - field.size(), '0') + field;
    fields += R"(, {"name": ")" + field + R"(", "type": "int32"})";
    columns += R"(, ")" + field + R"(": "Int32")";
  }
  columns += "}";
  std::string entities;
  for (int n = 0; n < 20; ++n) {
    entities += std::string(n == 0 ? "" : ", ") + R"({"name": ")" + group_name(n) +
                R"(", "fields": [)" + fields + R"(], "key": ["id"]})";
  }
  const sde::Model model = sde::load_neutral_model(R"({"entities": [)" + entities + "]}");
  std::string body = R"({"contract": 4, "project_id": ")" + kProject + R"(", "model_version": ")" +
                     model.version() + R"(", "map_version": 1, "groups": {)";
  const auto material = [&](const std::string& id, const std::string& entity,
                            const std::string& table) {
    return R"({"engine": "e", "id": ")" + id + R"(", "layout": {"tables": {")" + entity + R"(": ")" +
           table + R"("}, "columns": {")" + entity + R"(": )" + columns + "}}";
  };
  std::vector<std::string> tables;
  for (int n = 0; n < 20; ++n) {
    const std::string name = group_name(n);
    tables.push_back("cap_t_" + lower(name));
    tables.push_back("cap_c_" + lower(name));
    body += std::string(n == 0 ? "" : ", ") + "\"" + name + R"(": {"write_epoch": 1, "source": )" +
            material(name + "@source", name, tables[tables.size() - 2]) + R"(}, "derived": [)" +
            material(name + "@copy", name, tables.back()) +
            R"(, "lag_budget_ms": 60000}], "also_write": [")" + name + R"(@copy"]})";
  }
  body += "}}";
  sde::LoadOptions options;
  options.model = &model;
  const sde::PlacementMap map = sde::load_map(body, options);
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  for (const std::string& table : tables) side->grant(table);
  side->grant("sde_map_state");
  const std::string runtime = side->runtime_dsn();
  const std::size_t from = runtime.find("://") + 3;
  const std::string user = runtime.substr(from, runtime.find_first_of(":@", from) - from);
  root.run("ALTER USER `" + user + "` SETTINGS max_result_rows = " + std::to_string(cap));
  // The cap is in force for this login: the control.
  std::string capped_answer;
  try {
    (void)sde::live::ClickHouseAdmin(runtime).rows(
        "SELECT name FROM system.columns WHERE database = currentDatabase()");
  } catch (const std::exception& error) {
    capped_answer = error.what();
  }
  EXPECT_NE(capped_answer.find("396"), std::string::npos) << capped_answer;
  sde::ClickHouseEngine capped(runtime);
  capped.connect();
  { const sde::Session session(model, map, {{"e", &capped}}, with_project()); }
}

TEST(CatalogueReadClickHouse, ATransportThatFailsUnderTheReadRaises) {
  // A transport that fails under the read is raised as the first statement of the check by table
  // raised it: the opening stops, and the check does not go on table by table.
  const std::unique_ptr<Side> side = side_of("clickhouse");
  SDE_REQUIRE_SIDE(side, "clickhouse");
  const sde::Model model = groups_model(2);
  const sde::PlacementMap map = placed(model, "clickhouse", 2, "cx");
  sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
  const sde::detail::clickhouse::Target upstream =
      sde::detail::clickhouse::parse_dsn(side->operator_dsn());
  sde::live::ForwardingProxy proxy(upstream.host, upstream.port, [](const std::string& request) {
    return request.find("sorting_key, partition_key FROM system.tables WHERE database = "
                        "currentDatabase() AND has(") != std::string::npos
               ? sde::live::ForwardingProxy::Action::refuse
               : sde::live::ForwardingProxy::Action::relay;
  });
  sde::ClickHouseEngine through(sde::live::with_port(side->operator_dsn(), proxy.port()));
  through.connect();
  std::string refused;
  try {
    const sde::Session session(model, map, {{"e", &through}}, with_project());
  } catch (const sde::EngineError& error) {
    refused = error.what();
  }
  EXPECT_EQ(refused.rfind("ClickHouse transport failed", 0), 0U) << refused;
}
#endif

}  // namespace
