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

/// Each group a source and a copy on one binding, `e`, with a write generation (contract 4).
sde::PlacementMap placed(const sde::Model& model, const std::string& dialect, int groups,
                         const std::string& tag) {
  const std::string columns = R"({"id": ")" + sde::column_type("int64", dialect) +
                              R"(", "value": ")" + sde::column_type("int32", dialect) +
                              R"(", "at": ")" + sde::column_type("timestamptz", dialect) + R"("})";
  const auto material = [&](const std::string& id, const std::string& entity,
                            const std::string& table) {
    return R"({"engine": "e", "id": ")" + id + R"(", "layout": {"tables": {")" + entity + R"(": ")" +
           table + R"("}, "columns": {")" + entity + R"(": )" + columns + "}}}";
  };
  std::string body = R"({"contract": 4, "project_id": ")" + kProject + R"(", "model_version": ")" +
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
  const std::unique_ptr<Side> side = side_of(GetParam());
  SDE_REQUIRE_SIDE(side, GetParam());
  const std::unique_ptr<Counted> through = counted(*side);
  std::map<int, std::size_t> counts;
  for (const int groups : {1, 4, 20}) {
    const sde::Model model = groups_model(groups);
    const sde::PlacementMap map = placed(model, side->dialect(), groups, "n" + std::to_string(groups));
    sde::prepare_schema(model, map, {{"e", &side->engine()}}, kProject);
    const std::size_t before = through->statements();
    { const sde::Session session(model, map, {{"e", &through->engine()}}, with_project()); }
    counts[groups] = through->statements() - before;
  }
  EXPECT_GT(counts[1], 0U);
  EXPECT_EQ(counts[4], counts[1]);
  EXPECT_EQ(counts[20], counts[1]);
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

INSTANTIATE_TEST_SUITE_P(Engines, CatalogueRead, ::testing::ValuesIn(sde::live::dialects()),
                         sde::live::dialect_name);

}  // namespace
